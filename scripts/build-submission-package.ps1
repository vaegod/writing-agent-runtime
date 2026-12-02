param(
    [Parameter(Mandatory = $true)]
    [string]$StoryDir,
    [string]$SettingFile = ""
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

$storyPath = (Resolve-Path -LiteralPath $StoryDir).Path
$settingName = (-join ([char[]](0x8BBE, 0x5B9A))) + '.md'
$bodyName = (-join ([char[]](0x6B63, 0x6587))) + '.md'
$outputName = (-join ([char[]](0x6295, 0x7A3F, 0x5305))) + '.md'
$settingPath = if ($SettingFile) { (Resolve-Path -LiteralPath $SettingFile).Path } else { Join-Path $storyPath $settingName }
$bodyPath = Join-Path $storyPath $bodyName
$outputPath = Join-Path $storyPath $outputName

foreach ($requiredPath in @($settingPath, $bodyPath)) {
    if (-not (Test-Path -LiteralPath $requiredPath -PathType Leaf)) {
        throw "Missing required source file: $requiredPath"
    }
}

$setting = [System.IO.File]::ReadAllText($settingPath, [System.Text.Encoding]::UTF8)
$rawBody = [System.IO.File]::ReadAllText($bodyPath, [System.Text.Encoding]::UTF8).Trim()

function Normalize-SubmissionChapterMarkers {
    param(
        [Parameter(Mandatory = $true)]
        [string]$Text
    )

    $normalized = $Text
    $normalized = [regex]::Replace($normalized, '(?m)^\s*\*\*(\d+)\*\*\s*$', '$1')
    $normalized = [regex]::Replace($normalized, '(?m)^\s*(\d+)\s*[\u3001\.\uFF0E:\uFF1A]\s*$', '$1')
    $normalized = [regex]::Replace($normalized, '(?m)^\s*\u7B2C\s*(\d+)\s*[\u7AE0\u8282\u56DE]\s*$', '$1')
    return $normalized
}

function Assert-SubmissionChapterMarkers {
    param(
        [Parameter(Mandatory = $true)]
        [string]$Text
    )

    $lines = $Text -split "\r?\n"
    $expectedMarker = 1
    for ($index = 0; $index -lt $lines.Count; $index++) {
        $line = $lines[$index].Trim()
        if ([string]::IsNullOrWhiteSpace($line)) {
            throw "Blank line is not allowed in final正文 at body line $($index + 1)."
        }
        if ($line -match '^\d+$') {
            if ([int]$line -ne $expectedMarker) {
                throw "Unexpected chapter marker at body line $($index + 1): $line. Expected $expectedMarker."
            }
            $expectedMarker++
            continue
        }
        if ($line -match '^\*\*\d+\*\*$' -or
            $line -match '^\d+\s*[\u3001\.\uFF0E:\uFF1A]$' -or
            $line -match '^\u7B2C.+[\u7AE0\u8282\u56DE]$') {
            $lineNumber = $index + 1
            throw "Invalid submission chapter marker at body line ${lineNumber}: $line. Use plain Arabic numerals only, such as 1, 2, 3."
        }
    }
    if ($expectedMarker -eq 1) {
        throw "No numeric chapter markers were found in $bodyPath"
    }
}

$body = Normalize-SubmissionChapterMarkers -Text $rawBody
Assert-SubmissionChapterMarkers -Text $body

if ($body -match '\u6B63\u6587\u91CD\u5199\u65B9\u6848|\u91CD\u5199\u7B56\u7565|\u6267\u884C\u8BA1\u5212|\u8BF7\u786E\u8BA4\u662F\u5426\u91C7\u7EB3|\u6B63\u6587\u521B\u4F5C\u5373\u523B\u5F00\u59CB') {
    throw "正文 contains planning or generation instructions; format the story body before packaging."
}

if ($body -ne $rawBody) {
    $utf8NoBomForBody = [System.Text.UTF8Encoding]::new($false)
    [System.IO.File]::WriteAllText($bodyPath, $body + [Environment]::NewLine, $utf8NoBomForBody)
}

$cleanTitleLabel = -join ([char[]](0x5E72, 0x51C0, 0x6295, 0x7A3F, 0x6807, 0x9898))
$cleanTitlePrefix = '- ' + $cleanTitleLabel + [char]0xFF1A
$titlePattern = '(?m)^' + [regex]::Escape($cleanTitlePrefix) + '\s*(.+?)\s*$'
$titleMatch = [regex]::Match($setting, $titlePattern)
if (-not $titleMatch.Success) {
    throw "Could not find the clean-title field in $settingPath"
}
$title = $titleMatch.Groups[1].Value.Trim()

$leadLabel = -join ([char[]](0x4E3B, 0x5BFC, 0x8BED))
$leadHeading = '### ' + $leadLabel
$leadPattern = '(?ms)^' + [regex]::Escape($leadHeading) + '\s*\r?\n+\s*(.+?)(?=\r?\n\r?\n#{2,3} |\z)'
$leadMatch = [regex]::Match(
    $setting,
    $leadPattern
)
if (-not $leadMatch.Success) {
    throw "Could not find the primary-lead section in $settingPath"
}
$lead = $leadMatch.Groups[1].Value.Trim()

$leadCount = ([regex]::Replace($lead, '\s', '')).Length
if ($leadCount -lt 150 -or $leadCount -gt 250) {
    throw "Primary lead has $leadCount non-whitespace characters; expected 150-250."
}
if ([string]::IsNullOrWhiteSpace($body)) {
    throw "Body is empty: $bodyPath"
}
if ($title -match '^[《〈]|[》〉。！？!?；;：:]$') {
    throw "Clean title contains book-title brackets or trailing punctuation: $title"
}

$newline = [Environment]::NewLine
$packageLabel = -join ([char[]](0x6295, 0x7A3F, 0x5305))
$titleLabel = -join ([char[]](0x6807, 0x9898))
$leadOutputLabel = -join ([char[]](0x5BFC, 0x8BED))
$bodyOutputLabel = -join ([char[]](0x6B63, 0x6587))
$package = @(
    '# ' + $packageLabel
    ''
    '## ' + $titleLabel
    ''
    $title
    ''
    '## ' + $leadOutputLabel
    ''
    $lead
    ''
    '## ' + $bodyOutputLabel
    ''
    $body
) -join $newline

$utf8NoBom = [System.Text.UTF8Encoding]::new($false)
[System.IO.File]::WriteAllText($outputPath, $package + $newline, $utf8NoBom)

Write-Output $outputPath
