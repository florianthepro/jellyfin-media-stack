import argparse, csv, html, io, re, shutil, sys, tempfile, unicodedata, urllib.request, zipfile
import xml.etree.ElementTree as ET
from collections import defaultdict
from difflib import SequenceMatcher
from pathlib import Path

REPO_ZIP = 'https://codeload.github.com/iptv-org/epg/zip/refs/heads/master'
PRIORITY = ['pluto.tv','epgshare01.online','hd-plus.de','web.magentatv.de','sky.com','horizon.tv','m.tv.sms.cz','teleboy.ch','tv.blue.ch','programtv.onet.pl','plex.tv','i.mjh.nz']

def choose_file():
    try:
        import tkinter as tk
        from tkinter import filedialog
        root=tk.Tk(); root.withdraw()
        value=filedialog.askopenfilename(title='M3U-Datei auswählen',filetypes=[('M3U','*.m3u *.m3u8 *.txt'),('Alle Dateien','*.*')])
        root.destroy(); return value
    except Exception: return ''

def fetch(url, timeout=180):
    req=urllib.request.Request(url,headers={'User-Agent':'Mozilla/5.0 m3u-channels-builder-v2/1.0'})
    with urllib.request.urlopen(req,timeout=timeout) as r: return r.read()

def read_source(source):
    return (fetch(source,60).decode('utf-8-sig','replace') if re.match(r'^https?://',source,re.I) else Path(source).read_text(encoding='utf-8-sig',errors='replace'))

def parse_m3u(source):
    lines=read_source(source).splitlines(); out=[]
    for i,raw in enumerate(lines):
        line=raw.strip()
        if not line.startswith('#EXTINF:'): continue
        m=re.search(r'tvg-id="([^"]+)"',line,re.I)
        if not m: continue
        cid=m.group(1).strip(); name=line.rsplit(',',1)[-1].strip(); group=''
        gm=re.search(r'group-title="([^"]*)"',line,re.I)
        if gm: group=gm.group(1).strip()
        stream=''
        for n in lines[i+1:]:
            n=n.strip()
            if n.startswith('#EXTINF:'): break
            if n and not n.startswith('#'): stream=n; break
        out.append({'id':cid,'name':name,'group':group,'stream':stream})
    seen=set(); return [x for x in out if not (x['id'] in seen or seen.add(x['id']))]

def norm(s):
    s=unicodedata.normalize('NFKD',s).encode('ascii','ignore').decode().lower()
    s=re.sub(r'\[[^]]*\]|\([^)]*(?:p|geo|24/7)[^)]*\)',' ',s)
    s=re.sub(r'\b(?:germany|german|deutschland|de|dach|hd|sd|tv|channel|pluto|rakuten)\b',' ',s)
    return re.sub(r'[^a-z0-9]+','',s)

def base_id(cid): return re.sub(r'@[^@]+$','',cid)
def prio(site):
    try:return PRIORITY.index(site)
    except ValueError:return len(PRIORITY)+1

def load_defs(sites):
    byid=defaultdict(list); blank=[]
    files=list(Path(sites).rglob('*.channels.xml'))
    print(f'Prüfe {len(files)} offizielle Definitionsdateien ...')
    for p in files:
        try: root=ET.parse(p).getroot()
        except Exception: continue
        for n in root.findall('channel'):
            d={'id':(n.get('xmltv_id') or '').strip(),'site_id':(n.get('site_id') or '').strip(),'site':(n.get('site') or p.parent.name).strip(),'lang':(n.get('lang') or 'de').strip(),'name':(n.text or '').strip(),'source':str(p)}
            if not d['site_id'] or not d['site']: continue
            (byid[d['id']] if d['id'] else blank).append(d)
    for v in byid.values(): v.sort(key=lambda x:(0 if x['lang']=='de' else 1,prio(x['site']),x['site']))
    return byid,blank

def direct_provider(c):
    m=re.search(r'/plu-([0-9a-f]{20,})\.m3u8',c['stream'],re.I)
    if m: return {'site':'pluto.tv','site_id':m.group(1),'lang':'de','name':c['name'],'source':'derived from official Pluto channel UUID in stream URL'},'provider-id',1.0
    return None

def generic_match(c,blank):
    target=norm(c['name']); best=None
    if len(target)<5:return None
    for d in blank:
        dn=norm(d['name'])
        if not dn: continue
        score=SequenceMatcher(None,target,dn).ratio()
        if target==dn: score=1.0
        if best is None or score>best[0] or (score==best[0] and prio(d['site'])<prio(best[1]['site'])): best=(score,d)
    if best and best[0]>=0.92:return best[1],'name-match',best[0]
    return None

def choose(c,byid,blank):
    for key in (c['id'],base_id(c['id'])):
        if byid.get(key): return byid[key][0],('exact' if key==c['id'] else 'base-id'),1.0
    direct=direct_provider(c)
    if direct:return direct
    return generic_match(c,blank)

def main():
    ap=argparse.ArgumentParser(); ap.add_argument('m3u',nargs='?'); ap.add_argument('--output')
    a=ap.parse_args(); source=a.m3u or choose_file()
    if not source: print('Keine M3U gewählt.'); return 1
    out=Path(a.output).resolve() if a.output else (Path.cwd() if re.match(r'^https?://',source,re.I) else Path(source).resolve().parent)
    tmp=tempfile.mkdtemp(prefix='iptv-org-epg-v2-')
    try:
        chans=parse_m3u(source); print(f'Eindeutige M3U-Sender: {len(chans)}')
        data=fetch(REPO_ZIP); zipfile.ZipFile(io.BytesIO(data)).extractall(tmp)
        sites=list(Path(tmp).glob('epg-*/sites'))[0]; byid,blank=load_defs(sites)
        matched=[]; unmatched=[]; review=[]
        for c in chans:
            result=choose(c,byid,blank)
            if result:
                d,method,score=result; matched.append((c,d,method,score))
                if method=='name-match': review.append((c,d,method,score))
            else: unmatched.append(c)
        out.mkdir(parents=True,exist_ok=True)
        with (out/'channels.xml').open('w',encoding='utf-8',newline='') as f:
            f.write('<?xml version="1.0" encoding="UTF-8"?>\n<channels>\n')
            for c,d,m,s in matched:
                f.write('  <channel site="{}" lang="{}" xmltv_id="{}" site_id="{}">{}</channel>\n'.format(*[html.escape(x,quote=True) for x in (d['site'],d['lang'],c['id'],d['site_id'],c['name'])]))
            f.write('</channels>\n')
        def write(name,rows,header,fn):
            with (out/name).open('w',encoding='utf-8-sig',newline='') as f:
                w=csv.writer(f,delimiter=';');w.writerow(header)
                for r in rows:w.writerow(fn(r))
        write('mapping.csv',matched,['xmltv_id','Sendername','Gruppe','site','site_id','lang','Methode','Konfidenz','Quelle'],lambda r:[r[0]['id'],r[0]['name'],r[0]['group'],r[1]['site'],r[1]['site_id'],r[1]['lang'],r[2],f'{r[3]:.3f}',r[1]['source']])
        write('review.csv',review,['xmltv_id','Sendername','site','site_id','Treffername','Konfidenz'],lambda r:[r[0]['id'],r[0]['name'],r[1]['site'],r[1]['site_id'],r[1]['name'],f'{r[3]:.3f}'])
        write('unmatched.csv',unmatched,['xmltv_id','Sendername','Gruppe','Stream'],lambda c:[c['id'],c['name'],c['group'],c['stream']])
        print(f'Zugeordnet: {len(matched)} | davon Namensprüfung: {len(review)} | offen: {len(unmatched)}')
        print(f'Ausgabeordner: {out}')
        return 0
    finally: shutil.rmtree(tmp,ignore_errors=True)
if __name__=='__main__':
    code=main()
    if len(sys.argv)==1:
        try: input('Enter zum Beenden ...')
        except EOFError: pass
    raise SystemExit(code)
