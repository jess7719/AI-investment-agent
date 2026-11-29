param([Parameter(ValueFromRemainingArguments = $true)][string[]]$AwsArguments)

# Keep this project's short-lived login separate from other AWS profiles.
$projectRoot = Split-Path -Parent $PSScriptRoot
$awsState = Join-Path $projectRoot '.cache\aws-setup'
New-Item -ItemType Directory -Force -Path $awsState | Out-Null
$env:AWS_CONFIG_FILE = Join-Path $awsState 'config'
$env:AWS_SHARED_CREDENTIALS_FILE = Join-Path $awsState 'credentials'
$env:AWS_LOGIN_CACHE_DIRECTORY = Join-Path $awsState 'login-cache'
$env:AWS_PAGER = ''
$awsExecutable = Join-Path $awsState 'cli\Amazon\AWSCLIV2\aws.exe'
if (-not (Test-Path -LiteralPath $awsExecutable)) {
    $awsExecutable = (Get-Command aws -ErrorAction Stop).Source
}
& $awsExecutable @AwsArguments --profile fieldnote
exit $LASTEXITCODE
