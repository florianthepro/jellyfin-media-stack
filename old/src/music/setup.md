1: Install&Setup gamdl:
```
$py=Get-Command python -ErrorAction SilentlyContinue; if(-not $py){winget install Python.Python.3.12 --silent --accept-package-agreements --accept-source-agreements; $env:Path="$env:LOCALAPPDATA\Programs\Python\Python312;$env:LOCALAPPDATA\Programs\Python\Python312\Scripts;$env:Path"}; python -m pip install --upgrade "gamdl[widevine]"; $sc=(python -c "import sysconfig; print(sysconfig.get_path('scripts'))") 2>$null; if($sc -and -not ($env:Path -split ';' -contains $sc)){[Environment]::SetEnvironmentVariable("Path","$env:Path;$sc","User"); $env:Path+=";$sc"}; $gd="$HOME\.gamdl"; $md="$HOME\Music\gamdl"; if(-not(Test-Path $gd)){New-Item -ItemType Directory -Path $gd -Force|Out-Null}; if(-not(Test-Path $md)){New-Item -ItemType Directory -Path $md -Force|Out-Null}; $cfg="$gd\config.yml"; if(-not(Test-Path $cfg)){gamdl config init|Out-Null}; $yaml="download:`n  song_codec_priority:`n    - alac`n    - aac`noutput:`n  directory: '$md'`n  save_playlist: true`n"; if(Test-Path $cfg){Copy-Item $cfg "$cfg.bak" -Force}; [IO.File]::WriteAllText($cfg,$yaml,[Text.UTF8Encoding]::new($false)); gamdl config validate; if($LASTEXITCODE -ne 0){if(Test-Path "$cfg.bak"){Copy-Item "$cfg.bak" $cfg -Force}; throw "Validierung fehlgeschlagen – Backup wiederhergestellt."}; Write-Host "✅ Gamdl eingerichtet. Musikordner: $md"
```

2: gamdl auth -> media-user-token `<insert>Cookie-Editor</insert>`

3: Download:
```
gamdl library
```
-> Libery -> `Strg+A`
