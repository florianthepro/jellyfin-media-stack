1: Install docker

2: Install&Setup gamdl:
```
$p="$HOME\.gamdl\config.yml"; $bak="$p.bak"; Copy-Item $p $bak -Force; $s=[IO.File]::ReadAllText($p); $nl=if($s.Contains("`r`n")){"`r`n"}else{"`n"}; $s=[regex]::Replace($s,'(?ms)^  song_codec_priority:\r?\n.*?(?=^  [A-Za-z_][\w-]*:|\z)',"  song_codec_priority:$nl    - alac$nl    - aac$nl"); $s=[regex]::Replace($s,'(?m)^  directory:[^\r\n]*\r?$',"  directory: 'C:\Users\FlorianKutzer\Music\gamdl\florian'"); $s=[regex]::Replace($s,'(?m)^  fail_fast:[^\r\n]*\r?$','  fail_fast: false'); $s=[regex]::Replace($s,'(?m)^  save_playlist:[^\r\n]*\r?$','  save_playlist: true'); $s=[regex]::Replace($s,'(?m)^  lyrics_file_format:[^\r\n]*\r?$','  lyrics_file_format: lrc'); $s=[regex]::Replace($s,'(?m)^  embedded_lyrics_format:[^\r\n]*\r?$','  embedded_lyrics_format: text'); $s=[regex]::Replace($s,'(?m)^  no_lyrics_file:[^\r\n]*\r?$','  no_lyrics_file: false'); $s=[regex]::Replace($s,'(?m)^  disabled:[^\r\n]*\r?$','  disabled: false'); $s=[regex]::Replace($s,'(?m)^  save_metadata:[^\r\n]*\r?$','  save_metadata: false'); [IO.File]::WriteAllText($p,$s,[Text.UTF8Encoding]::new($false)); gamdl config validate; if($LASTEXITCODE -ne 0){Copy-Item $bak $p -Force; throw 'Validierung fehlgeschlagen; Sicherung wiederhergestellt.'}
```

3: gamdl auth -> media-user-token `<insert>Cookie-Editor</insert>`

4: Download:
```
gamdl library --output-dir "C:\Users`<insert>Benutzer</insert>`\Music\gamdl\" --library-auto-select albums,playlists,songs,music-videos
```
