param(
    [string]$AwInstallDir = "",
    [string]$AwConfigPath = "$env:LOCALAPPDATA\activitywatch\activitywatch\aw-qt\aw-qt.toml"
)

$ErrorActionPreference = "Stop"

$projectDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$sourceFile = Join-Path $projectDir "launcher\aw_work_ledger.cs"
$csc = Join-Path $env:WINDIR "Microsoft.NET\Framework64\v4.0.30319\csc.exe"

if (-not (Test-Path $csc)) {
    throw "未找到 .NET 编译器: $csc"
}

if ([string]::IsNullOrWhiteSpace($AwInstallDir)) {
    $candidates = @(
        (Join-Path $env:LOCALAPPDATA "Programs\ActivityWatch"),
        (Join-Path $env:LOCALAPPDATA "activitywatch"),
        (Join-Path ${env:ProgramFiles} "ActivityWatch"),
        (Join-Path ${env:ProgramFiles(x86)} "ActivityWatch")
    ) | Where-Object { $_ -and (Test-Path $_) }
    $AwInstallDir = $candidates | Select-Object -First 1
}

if ([string]::IsNullOrWhiteSpace($AwInstallDir) -or -not (Test-Path $AwInstallDir)) {
    throw "未找到 ActivityWatch 安装目录，请通过 -AwInstallDir 指定实际路径（例如: .\install_aw_autostart.ps1 -AwInstallDir 'C:\Path\To\ActivityWatch'）"
}

$moduleDir = Join-Path $AwInstallDir "aw-work-ledger"
$moduleExe = Join-Path $moduleDir "aw-work-ledger.exe"
New-Item -ItemType Directory -Path $moduleDir -Force | Out-Null

# Replace hardcoded projectDir dynamically in a temporary source copy if needed
$code = Get-Content -Path $sourceFile -Raw -Encoding UTF8
$escapedDir = $projectDir.Replace('"', '""')
$code = $code -replace 'const string workDir = @"[^"]*";', "const string workDir = @`"$escapedDir`";"
$tempCs = Join-Path $env:TEMP "aw_work_ledger_build.cs"
Set-Content -Path $tempCs -Value $code -Encoding UTF8

try {
    & $csc /nologo /target:winexe /optimize+ /out:$moduleExe $tempCs
    if ($LASTEXITCODE -ne 0) {
        throw "编译 aw-work-ledger.exe 失败 (exit $LASTEXITCODE)"
    }
}
finally {
    Remove-Item $tempCs -ErrorAction SilentlyContinue
}

Write-Output "已编译模块: $moduleExe"

# Update aw-qt.toml to autostart aw-work-ledger
$configDir = Split-Path -Parent $AwConfigPath
New-Item -ItemType Directory -Path $configDir -Force | Out-Null

$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
if (-not (Test-Path $AwConfigPath)) {
    $content = "[aw-qt]`r`nautostart_modules = [`"aw-server`", `"aw-watcher-afk`", `"aw-watcher-window`", `"aw-work-ledger`"]`r`n"
    [System.IO.File]::WriteAllText($AwConfigPath, $content, $utf8NoBom)
}
else {
    $lines = Get-Content -Path $AwConfigPath -Encoding UTF8
    $inSection = $false
    $updated = $false
    $result = New-Object System.Collections.Generic.List[string]
    foreach ($line in $lines) {
        if ($line -match '^\s*\[([^\]]+)\]\s*$') {
            if ($inSection -and -not $updated) {
                $result.Add('autostart_modules = ["aw-server", "aw-watcher-afk", "aw-watcher-window", "aw-work-ledger"]')
                $updated = $true
            }
            $inSection = ($Matches[1].Trim() -eq 'aw-qt')
            $result.Add($line)
            continue
        }
        if ($inSection -and -not $updated -and $line -match '^\s*#?\s*autostart_modules\s*=\s*\[(.*)\]\s*$') {
            $inner = $Matches[1]
            if ($inner -notmatch '"aw-work-ledger"') {
                $inner = ($inner.TrimEnd() + ', "aw-work-ledger"').TrimStart(', ')
            }
            $result.Add("autostart_modules = [$inner]")
            $updated = $true
            continue
        }
        $result.Add($line)
    }
    if ($inSection -and -not $updated) {
        $result.Add('autostart_modules = ["aw-server", "aw-watcher-afk", "aw-watcher-window", "aw-work-ledger"]')
        $updated = $true
    }
    if (-not $updated) {
        $result.Add('')
        $result.Add('[aw-qt]')
        $result.Add('autostart_modules = ["aw-server", "aw-watcher-afk", "aw-watcher-window", "aw-work-ledger"]')
    }
    [System.IO.File]::WriteAllText($AwConfigPath, ($result -join "`r`n") + "`r`n", $utf8NoBom)
}

Write-Output "已更新 ActivityWatch 自启配置: $AwConfigPath"
