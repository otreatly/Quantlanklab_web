"""Detect native changes outside the code executed by the publisher's private desktop."""
import ast
import hashlib
import json
from pathlib import Path


REFERENCE = Path(__file__).with_name("desktop-interfaces.json")
# These implementations run in the native worker. Their output is consumed by the browser.
NATIVE_METHODS = {
    "board_pid.py": {"calculate","Capture","RawAdcWindow","run_port","open_capture","result","capture_charts"},
    "quick_lab.py": {"QuickLab.pause_pumps","QuickLab.set_targets","QuickLab.set_pumps","QuickLab.choose_zero","QuickLab.end"},
}
# Only files with a corresponding protocol or filesystem reader in the browser are compared.
ADAPTED = {"__init__.py","algorithm_files.py","algorithm_host.py","board_firmware.py","board_pid.py",
           "controller_link.py","project_storage.py","protocol.py","quick_lab.py",
           "repeat_settings.py","run_data.py"}


def python_interface(path):
    try:
        tree = ast.parse(path.read_text(encoding="utf-8-sig"))
    except SyntaxError as exc:
        raise ValueError(f"绿色版 {path.name} 第 {exc.lineno} 行无法解析，请保存完整修改。") from None
    direct = NATIVE_METHODS.get(path.name, ())
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            node.body = [member for member in node.body if node.name + "." + getattr(member, "name", "") not in direct]
    tree.body = [node for node in tree.body if getattr(node, "name", "") not in direct]
    return ast.dump(tree, include_attributes=False).encode()


def inputs(root):
    program = root / "program"
    for path in sorted(program.rglob("*")):
        # Help, its renderer, and linked examples are read live by NativeHelp.
        if (path.is_file() and "__pycache__" not in path.parts
                and path != program / "quadtank/desktop_help.py" and not path.is_relative_to(program / "examples")
                and path.suffix.lower() not in (".md", ".pyc")):
            yield path


def source_stamp(root):
    result = []
    for path in inputs(root):
        stat = path.stat()
        result.append((path, stat.st_mtime_ns, stat.st_size))
    return tuple(result)


def interfaces(root):
    program = root / "program"
    result = {}
    for path in inputs(root):
        relative = path.relative_to(program).as_posix() if path.is_relative_to(program) else path.name
        if not path.is_relative_to(program / "firmware") and (
                path.parent != program / "quadtank" or path.name not in ADAPTED):
            continue
        if path.suffix == ".py":
            payload = python_interface(path)
        elif path.suffix == ".json":
            payload = json.dumps(json.loads(path.read_text(encoding="utf-8-sig")), sort_keys=True).encode()
        else:
            payload = path.read_bytes()
            if path.suffix.lower() in (".h", ".cpp", ".ino", ".txt"):
                payload = payload.replace(b"\r\n", b"\n")
        result[relative] = hashlib.sha256(payload).hexdigest()
    return result


def verify(root, layout, hardware):
    reference = json.loads(REFERENCE.read_text(encoding="utf-8"))
    current = interfaces(root)
    changed = sorted(k for k in current.keys() | reference["files"].keys() if current.get(k) != reference["files"].get(k))
    if hardware != reference["device"]:
        changed.append("板卡型号、模型标识或串口字段")
    if changed:
        raise ValueError("绿色版已变化，本次发布需要同步 网页与串口接口的适配。涉及 " + "、".join(changed) +
                         "。请按 Web 工程使用说明中的「双版本同步」核对后再发布。")


if __name__ == "__main__":
    import argparse
    from .desktop_source import DesktopSource

    parser = argparse.ArgumentParser(description="核对本机绿色版与 Web 适配。")
    parser.add_argument("--record-reviewed", action="store_true", help="在已完成适配和回归后记录本次接口基准")
    options = parser.parse_args()
    source = DesktopSource(check_interfaces=not options.record_reviewed)
    try:
        if options.record_reviewed:
            REFERENCE.write_text(json.dumps({"device":source.hardware, "files":interfaces(source.root)},
                                            indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(f"工作台源码  {source.root}")
    finally:
        source.close()
