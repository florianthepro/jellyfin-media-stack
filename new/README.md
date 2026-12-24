setup.sh: sync files from downtify to jellyfin
reset admin password 8099er:
```
sudo python3 -c 'import pathlib,json,secrets,hashlib,os; p=pathlib.Path("/opt/jfms/vaultune/admin-auth.json"); assert p.is_file(),"Vaultune-Authentifizierungsdatei fehlt"; password=secrets.token_urlsafe(24); salt=secrets.token_bytes(16); digest=hashlib.pbkdf2_hmac("sha256",password.encode(),salt,300000); tmp=p.with_name(p.name+"."+secrets.token_hex(8)+".tmp"); fd=os.open(tmp,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600); f=os.fdopen(fd,"w"); json.dump({"salt":salt.hex(),"hash":digest.hex()},f); f.close(); os.replace(tmp,p); print("\n=== VAULTUNE ADMIN ===\nBenutzer: admin\nPasswort:",password)' && sudo systemctl restart vaultune-bridge.service && sudo systemctl is-active --quiet vaultune-bridge.service && echo "Vaultune erfolgreich gestartet. GUI: http://127.0.0.1:8099"
```
