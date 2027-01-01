# Installs tokenReaper's command for Codex on Windows: copies the files it needs (install.files) to ~\.local\share\tokenreaper and puts
# reaper.cmd into ~\.local\bin. This folder is not needed afterwards. Run it again to update. Nothing is turned on and PATH is not changed.
#   powershell -ExecutionPolicy Bypass -File install.ps1
# Undo: delete ~\.local\bin\reaper.cmd, ~\.local\share\tokenreaper and ~\.harness
$ErrorActionPreference = 'Stop'
$here = $PSScriptRoot
function Fail($text) { [Console]::Error.WriteLine($text); exit 1 }

# The path as JSON: plain ASCII, whatever the console's encoding
$ask = 'import json, sys; print(json.dumps(sys.executable) if sys.version_info >= (3, 11) else 1)'
$py = $null
foreach ($try in @(@($env:PYTHON), @('py', '-3'), @('python'), @('python3'))) {
    if (-not $try[0] -or -not (Get-Command $try[0] -CommandType Application -ErrorAction SilentlyContinue)) { continue }
    $more = @($try | Select-Object -Skip 1)
    try { $said = & $try[0] @more -c $ask } catch { continue }
    if ($LASTEXITCODE -eq 0 -and "$said".StartsWith('"')) { $py = "$said" | ConvertFrom-Json; break }
}
if (-not $py) { Fail 'tokenReaper needs Python 3.11 or newer. Install it (winget install Python.Python.3.13), or name one: $env:PYTHON = "C:\path\to\python.exe"' }

$user = $env:USERPROFILE
$bin = Join-Path $user '.local\bin'
$cmd = Join-Path $bin 'reaper.cmd'
$app = Join-Path $user '.local\share\tokenreaper'
if ((Test-Path -LiteralPath $cmd) -and -not (Select-String -LiteralPath $cmd -SimpleMatch "tokenReaper's command" -Quiet)) { Fail "$cmd is another program; nothing was changed" }
if ((Test-Path -LiteralPath $app) -and -not (Test-Path -LiteralPath (Join-Path $app 'install.files'))) { Fail "$app is not tokenReaper's; nothing was changed" }

# cmd.exe reads the file in the console's code page: the home folder is left to its variable, and the rest has to be ASCII
$show = $py.Replace('%', '%%')
if ($show.StartsWith($user + '\', [StringComparison]::OrdinalIgnoreCase)) { $show = '%USERPROFILE%' + $show.Substring($user.Length) }
if ($show -match '[^\x20-\x7e]') { Fail "The path of Python holds characters a .cmd file cannot name safely: $py" }

if ($here -ne $app) {
    $new = "$app.new.$PID"
    $old = "$app.old.$PID"
    try {
        foreach ($f in Get-Content -LiteralPath (Join-Path $here 'install.files')) {
            $to = Join-Path $new $f
            [void][IO.Directory]::CreateDirectory((Split-Path $to))
            Copy-Item -LiteralPath (Join-Path $here $f) -Destination $to
        }
        if (Test-Path -LiteralPath $app) { [IO.Directory]::Move($app, $old) }
        try { [IO.Directory]::Move($new, $app) } catch { if (Test-Path -LiteralPath $old) { [IO.Directory]::Move($old, $app) }; throw }
    } finally {
        foreach ($d in $new, $old) { if (Test-Path -LiteralPath $d) { Remove-Item -LiteralPath $d -Recurse -Force } }
    }
}
[void][IO.Directory]::CreateDirectory($bin)
$lines = '@echo off', "rem tokenReaper's command, written by install.ps1", 'setlocal', 'set "TOKENREAPER_PYTHONPATH=%PYTHONPATH%"', 'set "PYTHONPATH=%~dp0..\share\tokenreaper"',
    ('"' + $show + '" -X utf8 -P -m harness.reaper %*')
[IO.File]::WriteAllText($cmd, ($lines -join "`r`n") + "`r`n", [Text.Encoding]::ASCII)
Write-Output "command: $cmd ($py)"
if (($env:PATH -split ';') -notcontains $bin) {
    Write-Output 'add it to your PATH, then open a new terminal:'
    Write-Output "  [Environment]::SetEnvironmentVariable('Path', [Environment]::GetEnvironmentVariable('Path', 'User') + ';$bin', 'User')"
}
foreach ($x in 'git', 'codex') {
    if (-not (Get-Command $x -CommandType Application -ErrorAction SilentlyContinue)) { Write-Output "still needed: $x (not found on PATH)" }
}
Write-Output 'on Windows these work for now: reaper do, reaper codex, reaper saved, reaper bill'
