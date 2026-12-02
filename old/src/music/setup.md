# Apple
1: Install&Setup gamdl:
```
$py=Get-Command python -ErrorAction SilentlyContinue; if(-not $py){winget install Python.Python.3.12 --silent --accept-package-agreements --accept-source-agreements; $env:Path="$env:LOCALAPPDATA\Programs\Python\Python312;$env:LOCALAPPDATA\Programs\Python\Python312\Scripts;$env:Path"}; python -m pip install --upgrade "gamdl[widevine]"; $sc=(python -c "import sysconfig; print(sysconfig.get_path('scripts'))") 2>$null; if($sc -and -not ($env:Path -split ';' -contains $sc)){[Environment]::SetEnvironmentVariable("Path","$env:Path;$sc","User"); $env:Path+=";$sc"}; $gd="$HOME\.gamdl"; $md="$HOME\Music\gamdl"; if(-not(Test-Path $gd)){New-Item -ItemType Directory -Path $gd -Force|Out-Null}; if(-not(Test-Path $md)){New-Item -ItemType Directory -Path $md -Force|Out-Null}; $cfg="$gd\config.yml"; if(Test-Path $cfg){Copy-Item $cfg "$cfg.bak" -Force}; $yaml="download:`n  song_codec_priority:`n    - aac`noutput:`n  directory: '$md'`n  save_playlist: true`n"; [IO.File]::WriteAllText($cfg,$yaml,[Text.UTF8Encoding]::new($false)); gamdl config validate; if($LASTEXITCODE -ne 0){if(Test-Path "$cfg.bak"){Copy-Item "$cfg.bak" $cfg -Force}; throw "Validierung fehlgeschlagen – Backup wiederhergestellt."}; Write-Host "✅ Gamdl eingerichtet (AAC). Musikordner: $md"
```

2: Download:
```
gamdl library
```
- Libery: -> media-user-token (you get it via app `Cookie-Editor` (App store) -> `Strg+A`

3: Nach Durchlauf auf fehler Prüfen:
<!--
Damit der Befehl immer nur den letzten Lauf sieht, überschreibe das Log bei jedem Lauf:
```
gamdl library --library-auto-select 2>&1 | Out-File -FilePath "$HOME\gamdl-last.log" -Encoding utf8
```
Befehl für windows anpassen
-->
```
$log="$HOME\gamdl-last.log"; if(-not(Test-Path $log)){throw "Log nicht gefunden: $log"}; [Console]::OutputEncoding=[Text.UTF8Encoding]::new(); $raw=[IO.File]::ReadAllText($log); $idx=$raw.LastIndexOf("Gamdl "); if($idx -gt 0){$raw=$raw.Substring($idx)}; $lines=$raw -split "`r?`n"; $fails=@(); for($i=0;$i -lt $lines.Count;$i++){ if($lines[$i] -match '✗\s+(.+)$'){ $title=$matches[1].Trim(); $err=$null; for($j=$i+1;$j -lt $lines.Count;$j++){ if($lines[$j] -match '✗\s+'){break}; if($lines[$j] -match '^([\w.]+(?:Error|Exception)):\s*(.+)$'){ $err="$($matches[1]): $($matches[2])" } }; $fails+=[pscustomobject]@{Track=$title;Error=$err} } }; if($fails.Count -eq 0){ Write-Host "✅ Keine fehlgeschlagenen Tracks im letzten Lauf." } else { Write-Host "=== $($fails.Count) fehlgeschlagene Tracks (letzter Lauf) ==="; $fails | Format-Table -AutoSize -Wrap; Write-Host "`n--- Gruppiert nach Fehler ---"; $fails | Group-Object Error | ForEach-Object { Write-Host "[$($_.Count)x] $($_.Name)"; $_.Group | ForEach-Object { Write-Host "   • $($_.Track)" } }; Write-Host "`n--- Titel zum manuellen Nachladen ---"; ($fails.Track -join "`n") }
```

---

# Spotifi

1: Installation:
```
py -m pip install --upgrade spotdl
```
2: Download (Current Folder):
```
spotdl --format flac download "playlist"
```
