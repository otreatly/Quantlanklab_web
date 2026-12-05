"""Compare the browser controls with the green desktop constructors and exercise the HTTPS workflow."""
import argparse
import gc
import ipaddress
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
from unittest.mock import patch

from server.store import Store
from server.lan import server_context
from server.httpd import Service

ROOT = Path(__file__).resolve().parents[1]


def desktop_layout(source, temporary_home):
    """Read Tk's actual controls and geometry managers. No screenshot, real project or serial access."""
    import tkinter as tk
    from tkinter import ttk

    sys.dont_write_bytecode = True
    sys.path.insert(0, str(source / "program"))
    from quadtank import desktop

    with patch("quadtank.desktop_config.ports", return_value=[]), patch("quadtank.calibration_page.ports", return_value=[]):
        root = tk.Tk()
        root.withdraw()
        app = desktop.Desktop(root, temporary_home)
        root.update_idletasks()
        toolbar = app.end_button.master
        # Tk packs the four header buttons from the right edge toward the title.
        header = [b.cget("text") for b in reversed(toolbar.pack_slaves()) if isinstance(b, ttk.Button)]
        ref = {
            "title":root.title(),
            "tabs":[app.notebook.tab(tab, "text").split()[0] for tab in app.notebook.tabs()],
            "header":header,
            "charts":[chart.title for chart in app.live_plots.charts],
            "modes":[w.cget("text") for w in next(w for w in app.config_card.winfo_children()
                     if any(isinstance(c, ttk.Radiobutton) for c in w.winfo_children())).pack_slaves()
                     if isinstance(w, ttk.Radiobutton)],
            "history":[app.tree.heading(c,"text") for c in app.tree["columns"]],
            "stages":[app.form.stage_editor.tree.heading(c,"text") for c in app.form.stage_editor.tree["columns"]],
            "routes":list(app.form.routes[0]["values"]),
            "sensors":[v.get().splitlines()[0] for v in app.calibration.sensor_values],
            "colors":{"--bg":desktop.BACKGROUND, "--ink":desktop.INK, "--line":desktop.LINE, "--accent":desktop.ACCENT},
        }
        app.history_worker.shutdown(wait=True)
        root.destroy()
    del toolbar, app, root
    gc.collect()
    return ref


def check(baseline):
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        ref = desktop_layout(baseline, base) if baseline else None
        layout = base / "layout.json"
        layout.write_text(json.dumps(ref, ensure_ascii=False), encoding="utf-8")
        accounts = Store(base / "test.db")
        accounts.create_user("界面验收", "1")
        context, _ = server_context(accounts, "127.0.0.1")
        from server.desktop_source import source_root
        real = baseline or source_root()
        fixture = base / "同步验收绿色版"
        from tests.test_desktop_source import source_fixture
        source_fixture(real,fixture)
        guide=fixture/"使用说明.md"
        with patch.dict(os.environ, TANK_WORKBENCH_ROOT=str(fixture)):
            server = Service(("127.0.0.1", 0), accounts, tls_context=context,
                             local_subnet=ipaddress.ip_network("127.0.0.0/8"))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            subprocess.run(["node", str(ROOT/"tests/browser_ui.cjs"), server.origin, str(layout), str(guide)],
                           check=True, cwd=ROOT, timeout=100)
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    default = ROOT.parent / "水箱实验工作台"
    parser.add_argument("--baseline", type=Path, default=default if default.is_dir() else None)
    check(parser.parse_args().baseline)
