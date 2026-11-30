param([string] $Entry)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$probe = "import platform, struct, sys; print(int(sys.platform == 'win32' and sys.version_info[:2] == (3, 11) and struct.calcsize('P') == 8 and platform.machine().lower() in ('amd64', 'x86_64')))"

function Test-Python311([string] $Path) {
    if (-not $Path -or [IO.Path]::GetFileName($Path) -ine 'python.exe') {
        return $false
    }
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) {
        return $false
    }
    if ($Path -match '[\\/]Microsoft[\\/]WindowsApps[\\/]python\.exe$') {
        return $false
    }
    try {
        $answer = & $Path -I -S -c $probe 2>$null
        return ($LASTEXITCODE -eq 0 -and ($answer -join '') -eq '1')
    } catch {
        return $false
    }
}

function Find-Python311 {
    if ($env:LOCALGUARDRAIL_PYTHON) {
        $path = $env:LOCALGUARDRAIL_PYTHON
        if (([IO.Path]::IsPathRooted($path)) -and (Test-Python311 $path)) {
            return $path
        }
        throw 'LOCALGUARDRAIL_PYTHON must point to the absolute path of a Python 3.11 x64 python.exe.'
    }

    $launcher = Get-Command py.exe -CommandType Application -ErrorAction SilentlyContinue
    if ($launcher) {
        foreach ($line in (& $launcher.Source -0p 2>$null)) {
            if ($line -match '^\s+-(?:V:)?(?:PythonCore/)?3\.11(?:-64)?\s+\*?\s*(.+python\.exe)\s*$') {
                $path = $Matches[1]
                if (Test-Python311 $path) { return $path }
            }
        }
    }

    foreach ($key in @(
        'HKCU:\Software\Python\PythonCore\3.11\InstallPath',
        'HKLM:\Software\Python\PythonCore\3.11\InstallPath'
    )) {
        try {
            $installation = Get-Item -LiteralPath $key
        } catch {
            continue
        }
        $path = $installation.GetValue('ExecutablePath')
        if (-not $path -and $installation.GetValue('')) {
            $path = Join-Path ($installation.GetValue('')) 'python.exe'
        }
        if (Test-Python311 $path) { return $path }
    }

    if ($env:PYENV_ROOT) {
        $versions = Join-Path $env:PYENV_ROOT 'versions'
        if (Test-Path -LiteralPath $versions -PathType Container) {
            $installations = Get-ChildItem -LiteralPath $versions -Directory |
                Where-Object { $_.Name -match '^3\.11\.\d+$' } |
                Sort-Object { [version]$_.Name } -Descending
            foreach ($installation in $installations) {
                $path = Join-Path $installation.FullName 'python.exe'
                if (Test-Python311 $path) { return $path }
            }
        }
    }

    foreach ($command in (Get-Command python.exe -CommandType Application -All -ErrorAction SilentlyContinue)) {
        if (Test-Python311 $command.Source) { return $command.Source }
    }
    throw 'Python 3.11 x64 was not found. Install it, or set LOCALGUARDRAIL_PYTHON to its full python.exe path. See README.md.'
}

try {
    $python = Find-Python311
} catch {
    [Console]::Error.WriteLine($_.Exception.Message)
    exit 2
}

if ($args.Count -eq 1 -and $args[0] -ceq '--check-python') {
    Write-Output "Python 3.11 x64: $python"
    exit 0
}

Set-Location -LiteralPath $root
if ($Entry -eq 'demo') {
    & $python -E -B -X utf8 'competition_showcase.py' @args
} elseif ($Entry -in @('rag', 'ollama')) {
    & $python -E -B -X utf8 'competition_start.py' $Entry @args
} else {
    throw 'Unknown launch entry.'
}
exit $LASTEXITCODE
