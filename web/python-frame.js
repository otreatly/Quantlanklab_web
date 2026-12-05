'use strict';

// The frame has an opaque origin. No account, directory or serial handle enters the worker.
const runtimeFiles = new Map();
function runtimeFile(base,name) {
  const url=base+'/python/0.27.7/'+name;
  if(!runtimeFiles.has(url))runtimeFiles.set(url,fetch(url,{credentials:'omit'}).then(async response=>{
    if(!response.ok)throw Error('无法读取 Python 运行文件 '+name+'（'+response.status+'）。');
    return [url,await response.blob()];
  }).catch(error=>{runtimeFiles.delete(url);throw error;}));
  return runtimeFiles.get(url);
}
window.addEventListener('message', (event) => {
  if (event.source !== parent || !event.ports[0] || event.origin !== new URL(location.href).origin) return;
  const base = event.origin, port = event.ports[0];
  const entry = 'self.runtimeBase=' + JSON.stringify(base) + ';importScripts(' + JSON.stringify(base + '/python-worker.js') + ')';
  const url = URL.createObjectURL(new Blob([entry], {type:'text/javascript'}));
  let worker;
  try {worker=new Worker(url);} catch(e){
    URL.revokeObjectURL(url);port.postMessage({fatal:e.message||'浏览器 Python 无法启动。'});port.close();return;
  }
  worker.onmessage = ({data}) => port.postMessage(data);
  worker.onerror = (e) => port.postMessage({fatal:e.message || '浏览器 Python 无法启动。'});
  let closed=false, initialized=false;
  function close() {
    closed=true;
    worker.terminate(); port.close(); URL.revokeObjectURL(url);
    window.removeEventListener('pagehide',close);
  }
  port.onmessage = async ({data}) => {
    if(data.close){close();return;}
    try {
      // Each run gets its own interpreter; the sandbox keeps only immutable distribution files.
      const files=initialized?[]:['pyodide.asm.wasm','python_stdlib.zip','pyodide-lock.json'];
      if(data.op==='load' && data.data.numpy)files.push('numpy-2.0.2-cp312-cp312-pyodide_2024_0_wasm32.whl');
      const assets=await Promise.all(files.map(name=>runtimeFile(base,name)));
      if(!closed){worker.postMessage({...data,assets});initialized=true;}
    }catch(e){if(!closed)port.postMessage({fatal:e.message});}
  };
  window.addEventListener('pagehide',close,{once:true});
});
