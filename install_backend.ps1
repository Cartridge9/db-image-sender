param([Parameter(Mandatory)][string]$Project)
$ErrorActionPreference = 'Stop'
$backend = Join-Path (Resolve-Path -LiteralPath $Project) 'backend'
$entry = Join-Path $backend 'main.py'
$content = [IO.File]::ReadAllText($entry)
$anchor = 'app.include_router(auth.router)'
if (-not $content.Contains($anchor)) { throw 'Unexpected backend/main.py structure' }
foreach ($mapping in @(@('vision_ingest.py','routers/vision_ingest.py'), @('setup_vision.py','setup_vision.py'), @('cleanup_test_images.py','cleanup_test_images.py'))) {
    Copy-Item -LiteralPath (Join-Path "$PSScriptRoot/server" $mapping[0]) -Destination (Join-Path $backend $mapping[1])
}
if (-not $content.Contains('app.include_router(vision_ingest.router)')) {
    $newline = if ($content.Contains("`r`n")) { "`r`n" } else { "`n" }
    $content = $content.Replace('from backend.security import require_user', "from backend.routers import vision_ingest${newline}from backend.security import require_user")
    $content = $content.Replace($anchor, "app.include_router(vision_ingest.router)${newline}$anchor")
    [IO.File]::WriteAllText($entry, $content, [Text.UTF8Encoding]::new($false))
}

