$ErrorActionPreference = 'Stop'
$entry = Join-Path $PSScriptRoot 'scripts/installer.py'
foreach ($name in 'py', 'python', 'python3') {
    $exe = Get-Command $name -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $exe) { continue }
    $prefix = @()
    if ($name -eq 'py') { $prefix = @('-3') }
    $valid = & $exe.Source @prefix -B -c 'import sys; print(int(sys.version_info >= (3, 9)))' 2>$null
    if ($LASTEXITCODE -eq 0 -and $valid -eq '1') {
        & $exe.Source @prefix -X utf8 -B $entry @args
        exit $LASTEXITCODE
    }
}
throw 'Techne requires Python 3.9 or later (py -3, python or python3).'
