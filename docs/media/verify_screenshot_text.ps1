param(
  [Parameter(Mandatory = $true)][string]$Path,
  [string]$Expected = ""
)

# Verify that a PR screenshot contains rendered text, not Qt offscreen tofu.
# Uses Windows OCR, which is already available on the supported platform.

Add-Type -AssemblyName System.Runtime.WindowsRuntime
[Windows.Storage.StorageFile, Windows.Foundation, ContentType = WindowsRuntime] | Out-Null
[Windows.Storage.Streams.IRandomAccessStream, Windows.Foundation, ContentType = WindowsRuntime] | Out-Null
[Windows.Graphics.Imaging.BitmapDecoder, Windows.Foundation, ContentType = WindowsRuntime] | Out-Null
[Windows.Graphics.Imaging.SoftwareBitmap, Windows.Foundation, ContentType = WindowsRuntime] | Out-Null
[Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType = WindowsRuntime] | Out-Null
[Windows.Media.Ocr.OcrResult, Windows.Foundation, ContentType = WindowsRuntime] | Out-Null
[Windows.Globalization.Language, Windows.Foundation, ContentType = WindowsRuntime] | Out-Null

$asTaskGeneric = [System.WindowsRuntimeSystemExtensions].GetMethods() |
  Where-Object { $_.Name -eq 'AsTask' -and $_.IsGenericMethod -and $_.GetParameters().Count -eq 1 } |
  Select-Object -First 1

function Await-Op($operation, [type]$resultType) {
  $method = $asTaskGeneric.MakeGenericMethod($resultType)
  $task = $method.Invoke($null, @($operation))
  return $task.GetAwaiter().GetResult()
}

if (-not (Test-Path -LiteralPath $Path)) {
  Write-Error "Screenshot not found: $Path"
  exit 1
}

$resolvedPath = (Resolve-Path -LiteralPath $Path).ProviderPath
$file = Await-Op ([Windows.Storage.StorageFile]::GetFileFromPathAsync($resolvedPath)) ([Windows.Storage.StorageFile])
$stream = Await-Op ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
$decoder = Await-Op ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
$bitmap = Await-Op ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
$engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage([Windows.Globalization.Language]::new("en-US"))
if ($null -eq $engine) {
  $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
}
if ($null -eq $engine) {
  Write-Error "No OCR language pack is available; cannot verify screenshot text."
  exit 1
}
$result = Await-Op ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
$text = $result.Text
$foldedText = $text.ToLowerInvariant()
$tokens = @($text -split '\s+' | Where-Object { $_ -ne '' })
$words = $tokens.Count
$placeholderTokens = @($tokens | Where-Object { $_ -match '^[oO0]{5,}$' }).Count
Write-Output "OCR words: $words"
Write-Output "Placeholder tokens: $placeholderTokens"
Write-Output ("OCR text: " + $text.Substring(0, [Math]::Min(600, $text.Length)))

if ($words -lt 3 -or $placeholderTokens -ge 5) {
  Write-Error "Screenshot looks like Qt offscreen placeholder boxes rather than rendered text."
  exit 1
}

$expectedWords = @(
  $Expected -split ',' |
    ForEach-Object { $_.Trim() } |
    Where-Object { $_ -ne '' }
)
$missing = @()
foreach ($word in $expectedWords) {
  if (-not $foldedText.Contains($word.ToLowerInvariant())) {
    $missing += $word
  }
}
if ($missing.Count -gt 0) {
  Write-Error ("Missing expected text: " + ($missing -join ', '))
  exit 1
}

Write-Output "Screenshot text verified."
