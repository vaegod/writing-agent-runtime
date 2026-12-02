param(
    [Parameter(Mandatory = $true)]
    [string[]]$Names,

    [string]$ExcludePath
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

$workspaceRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$storyDirName = -join ([char[]](0x77ED, 0x7BC7))
$topicLedgerName = (-join ([char[]](0x9009, 0x9898, 0x5E93))) + '.md'
$storyRoot = Join-Path $workspaceRoot $storyDirName
$topicLedger = Join-Path $workspaceRoot $topicLedgerName
$searchTargets = @($storyRoot, $topicLedger)

$excludePrefix = $null
$pathComparison = [System.StringComparison]::Ordinal
if (-not [string]::IsNullOrWhiteSpace($ExcludePath)) {
    $separator = [System.IO.Path]::DirectorySeparatorChar
    $separators = [char[]]@($separator, [System.IO.Path]::AltDirectorySeparatorChar)
    $excludePrefix = (Resolve-Path -LiteralPath $ExcludePath).Path.TrimEnd($separators) + $separator
    if ([System.Environment]::OSVersion.Platform -eq [System.PlatformID]::Win32NT) {
        $pathComparison = [System.StringComparison]::OrdinalIgnoreCase
    }
}

$hasCollision = $false
$expandedNames = @(
    foreach ($entry in $Names) {
        $entry -split '\s*,\s*'
    }
)

foreach ($name in $expandedNames) {
    if ([string]::IsNullOrWhiteSpace($name)) {
        continue
    }

    $rgCommand = Get-Command rg -ErrorAction SilentlyContinue
    if ($null -ne $rgCommand) {
        $hits = @(
            & $rgCommand.Source --files-with-matches --fixed-strings --glob '*.md' -- $name @searchTargets 2>$null
        )
    }
    else {
        # Keep the tool usable on a clean Windows machine where ripgrep is not
        # installed. This fallback is slower but preserves fixed-string semantics.
        $hits = @()
        foreach ($target in $searchTargets) {
            if (Test-Path -LiteralPath $target -PathType Leaf) {
                $files = @(Get-Item -LiteralPath $target)
            }
            elseif (Test-Path -LiteralPath $target -PathType Container) {
                $files = @(Get-ChildItem -LiteralPath $target -Recurse -File -Filter '*.md' -ErrorAction SilentlyContinue)
            }
            else {
                $files = @()
            }
            foreach ($file in $files) {
                try {
                    if ([System.IO.File]::ReadAllText($file.FullName, [System.Text.Encoding]::UTF8).Contains($name)) {
                        $hits += $file.FullName
                    }
                }
                catch [System.IO.IOException] {
                    continue
                }
            }
        }
    }

    if ($null -ne $excludePrefix) {
        $hits = @($hits | Where-Object {
            $resolvedHit = [System.IO.Path]::GetFullPath($_)
            -not $resolvedHit.StartsWith($excludePrefix, $pathComparison)
        })
    }

    if ($hits.Count -gt 0) {
        $hasCollision = $true
        Write-Output "COLLISION: $name"
        $hits | ForEach-Object { Write-Output "  $_" }
    }
    else {
        Write-Output "AVAILABLE: $name"
    }
}

if ($hasCollision) {
    exit 2
}
