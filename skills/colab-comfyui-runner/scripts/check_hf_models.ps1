param(
    [Parameter(Mandatory=$true)]
    [string]$RepoId,
    [string]$Filter = ""
)

$url = "https://huggingface.co/api/models/$RepoId/tree/main?recursive=true"
$items = Invoke-RestMethod -Uri $url
$files = $items | Where-Object { $_.type -eq 'file' }
if ($Filter -ne "") {
    $files = $files | Where-Object { $_.path -match $Filter }
}
$files | Select-Object path, @{n='GB';e={[math]::Round($_.size / 1GB, 2)}} | Format-Table -AutoSize
