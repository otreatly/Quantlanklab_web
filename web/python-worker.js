'use strict';

let python, logText = '';
const runtimeFiles=new Map(), fetchResource=self.fetch.bind(self);
self.fetch=(resource,options)=>{
  const url=typeof resource==='string'?resource:resource.url||String(resource);
  const blob=runtimeFiles.get(url);
  return blob?Promise.resolve(new Response(blob)):fetchResource(resource,options);
};
function printLine(text) {
  if (logText.length < 65536) logText += String(text).slice(0, 65536 - logText.length) + '\n';
}
const bootstrap = `
import ast, hashlib, inspect, json, os, sys, types
from pathlib import Path
_root = Path('/project')
_root.mkdir(exist_ok=True)
os.chdir(_root)

def _inspect_file(location, entry):
    path = Path(location)
    data = path.read_bytes()
    tree = ast.parse(data, filename=location)
    names = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.extend(item.name for item in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = '.' * node.level + (node.module or '')
            names.append(base)
            names.extend(base + ('.' if node.module else '') + item.name for item in node.names if item.name != '*')
    info = {}
    funcs = {node.name: node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
    if entry:
        for name, argc in (('step', 3), ('initialize', 1)):
            fn = funcs.get(name)
            if not fn:
                if name == 'step':
                    raise ValueError('缺少 step(model, observation, state)。')
                continue
            args = fn.args
            positional = len(args.posonlyargs) + len(args.args)
            if not fn.decorator_list and (isinstance(fn, ast.AsyncFunctionDef) or positional - len(args.defaults) > argc
                    or (not args.vararg and positional < argc) or None in args.kw_defaults):
                raise ValueError(f'{name} 必须是可用 {argc} 个位置参数调用的同步函数。')
    for node in tree.body if entry else ():
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(isinstance(t, ast.Name) and t.id == 'ALGORITHM' for t in targets):
                info = ast.literal_eval(node.value)
    return dict(imports=names, info=info, synchronous_step='step' in funcs, digest=hashlib.sha256(data).hexdigest())

def _load_entry(entry):
    global _module, _step
    src = Path(entry).read_bytes()
    sys.path[:0] = [str(Path(entry).parent), str(_root)]
    module = types.ModuleType('_workbench_controller')
    module.__file__ = entry
    sys.modules[module.__name__] = module
    try:
        exec(compile(src, entry, 'exec', dont_inherit=True), module.__dict__)
    except ModuleNotFoundError as error:
        raise ImportError(f'浏览器 Python 找不到模块 {error.name}。请核对项目模块和浏览器运行环境支持的依赖。') from error
    _module = module
    _step = module.step
    if inspect.iscoroutinefunction(_step) or inspect.isgeneratorfunction(_step) or inspect.isasyncgenfunction(_step):
        raise ValueError('step 必须是同步函数。')
    inspect.signature(_step).bind(None, None, None)
    if hasattr(module, 'initialize'):
        fn = module.initialize
        if inspect.iscoroutinefunction(fn) or inspect.isgeneratorfunction(fn) or inspect.isasyncgenfunction(fn):
            raise ValueError('initialize 必须是同步函数。')
        inspect.signature(fn).bind(None)

def _begin(entry, model):
    global _model, _state, _first
    _model, _first, module = model, None, _module
    if hashlib.sha256(Path(entry).read_bytes()).hexdigest() != model['algorithm_sha256']:
        raise ValueError('算法文件已变化，请重新选择。')
    _state = module.initialize(model) if hasattr(module, 'initialize') else {}
    return str(getattr(module, 'MODEL_ID', 'py-' + model['algorithm_sha256'][:16]))

def _tick(frame):
    global _first
    if _first is None:
        _first = frame['board_ms']
    frame['t_s'] = (frame['board_ms'] - _first) / 1000
    _model['targets_cm'] = dict(frame['targets_cm'])
    inputs = _step(_model, frame, _state)
    if not isinstance(inputs, dict) or set(inputs) != set(_model['inputs']):
        raise ValueError('step 必须返回 pump_a_pwm 和 pump_b_pwm。')
    for key, value in inputs.items():
        limits = _model['inputs'][key]
        if type(value) is not int or not limits['min'] <= value <= limits['max']:
            raise ValueError(key + ' 需为允许范围内的整数。')
    return inputs
`;
async function execute(op, data) {
  if (!python) {
    const runtime = self.runtimeBase + '/python/0.27.7/';
    importScripts(runtime + 'pyodide.js');
    python = await loadPyodide({indexURL:runtime, stdout:printLine, stderr:printLine});
    python.runPython(bootstrap);
  }
  if (op === 'file' || op === 'inspect') {
    const path = data.path;
    if (!path.startsWith('/project/') && !path.startsWith('/selected/')) throw Error('算法文件路径无效。');
    python.FS.mkdirTree(path.slice(0,path.lastIndexOf('/')));
    python.FS.writeFile(path, new Uint8Array(data.bytes));
    python.globals.set('_entry_path', path);
    python.globals.set('_entry_file', data.entry !== false);
    try {
      return JSON.parse(python.runPython('json.dumps(_inspect_file(_entry_path, _entry_file), allow_nan=False)'));
    } finally {
      if(op==='inspect')python.FS.unlink(path);
    }
  }
  if (op === 'load') {
    if (data.numpy) await python.loadPackage('numpy');
    python.globals.set('_entry_path', data.entry);
    python.runPython('_load_entry(_entry_path)');
    return null;
  }
  if (op === 'prepare') {
    python.globals.set('_entry_path', data.entry);
    python.globals.set('_payload', JSON.stringify(data.model));
    return python.runPython('_begin(_entry_path, json.loads(_payload))');
  }
  if (op === 'step') {
    python.globals.set('_payload', JSON.stringify(data));
    return JSON.parse(python.runPython('json.dumps(_tick(json.loads(_payload)), allow_nan=False)'));
  }
  throw Error('未知的算法操作。');
}
self.onmessage = async ({data:{id, op, data, assets}}) => {
  for(const [url,blob] of assets)runtimeFiles.set(url,blob);
  logText = '';
  try {
    const value = await execute(op, data);
    self.postMessage({id, value, log:logText});
  } catch (e) {
    const error=String(e.message || e).slice(-4000);
    self.postMessage(python ? {id,error,log:logText} : {id,fatal:'本机 Python 环境加载失败。'+error});
  }
};
