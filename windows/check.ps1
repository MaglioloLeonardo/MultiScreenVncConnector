# Run from a Python environment containing pyinstaller, av and pygame-ce.
$ErrorActionPreference = 'Stop'
Push-Location (Split-Path $PSScriptRoot -Parent)
$previous = $env:PYTHONPATH
try {
    $env:PYTHONPATH = "$PWD\tests;$PWD"
    python -B -m unittest -v test_controls test_windows test_updates test_displays test_pointers test_tunnel.Messages test_tunnel.SavedSettings test_tunnel.Unchanged test_rustdesk.SavedFile test_connection.File test_images.Decoder test_tunnel.RealPlink.test_opens_and_frees_the_port test_tunnel.RealPlink.test_no_reconnect_when_switched_off test_tunnel.RealPlink.test_reconnects_after_a_drop
    if ($LASTEXITCODE -ne 0) { throw 'Windows tests failed' }
    $env:PYTHONPATH = $previous
    $version = python -B -c "from version import VERSION; print(VERSION)"
    if ($LASTEXITCODE -ne 0) { throw 'Cannot read the program version' }
    python -m PyInstaller --onefile --windowed --noupx --noconfirm --clean --name "VNC.Tunnel.Manager" --icon tools/icon.ico --add-data "tools;tools" --add-data "mpx_server.py;." --hidden-import video_window vnc_tunnel_manager.pyw
    if ($LASTEXITCODE -ne 0) { throw 'PyInstaller failed' }
    $exe = Join-Path $PWD 'dist\VNC.Tunnel.Manager.exe'
    $probe = Start-Process -FilePath $exe -ArgumentList '--check-install', $version -Wait -PassThru
    if ($probe.ExitCode -ne 0) { throw 'Packaged program failed the startup check' }
    Write-Output "Verified $exe (version $version)"
} finally {
    $env:PYTHONPATH = $previous
    Pop-Location
}
