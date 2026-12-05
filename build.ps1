param([string]$Python = "$PSScriptRoot\.venv\Scripts\python.exe", [string]$DistPath = "dist")
$ErrorActionPreference = 'Stop'
Push-Location $PSScriptRoot
try {
    & $Python -B -X utf8 -c "from server.desktop_source import DesktopSource; source = DesktopSource(strict=False); print(source.interface_detail) if source.interface_detail else None; source.close()"
    if ($LASTEXITCODE -ne 0) { throw 'Cannot read the portable workbench for this build.' }
    # Some CPython distributions load a certificate distrust policy beside ssl.py.
    # Keep the builder's policy in both executables, in the same module-relative location.
    $policyFile = & $Python -B -c "from pathlib import Path; import ssl; ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER); print(Path(ssl.__file__).with_name('codex-rejected-cas.pem'))"
    if ($LASTEXITCODE -ne 0) { throw 'Cannot locate Python TLS resources.' }
    $tlsData = @()
    if (Test-Path -LiteralPath $policyFile -PathType Leaf) {
        $tlsData += @('--add-data', "$policyFile;.")
    }
    & $Python -m PyInstaller --noconfirm --clean --onefile --exclude-module quadtank --exclude-module serial --console --hide-console hide-early --name workbench-server --paths . --specpath .build --workpath .build/work --distpath $DistPath @tlsData --add-data "$PSScriptRoot\web;web" --add-data "$PSScriptRoot\server\desktop_source.py;server" --add-data "$PSScriptRoot\server\native_run.py;server" --add-data "$PSScriptRoot\server\native_view.py;server" --add-data "$PSScriptRoot\server\browser_workbench.py;server" --add-data "$PSScriptRoot\server\desktop-interfaces.json;server" workbench_server.py
    if ($LASTEXITCODE -ne 0) { throw 'Server build failed.' }
} finally {
    Pop-Location
}

