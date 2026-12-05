"""Run only on CI to inspect whether approved Overpass hosts answer with OSM JSON."""
import json
import urllib.error
import urllib.parse
import urllib.request

payload=urllib.parse.urlencode({'data':'[out:json][timeout:10];node["shop"](56.82,35.86,56.84,35.90);out 1;'}).encode()
for endpoint in ('https://overpass.private.coffee/api/interpreter',
                 'https://maps.vk.com/osm/tools/overpass/api/interpreter'):
    req=urllib.request.Request(endpoint,data=payload,headers={
        'User-Agent':'LiniyaDesktop/1.1 (contact: https://github.com/uraosnova11-ops/shame-exe)',
        'Content-Type':'application/x-www-form-urlencoded','Accept':'application/json'})
    try:
        with urllib.request.urlopen(req,timeout=18) as response:
            data=response.read(150_000)
            try: parsed=json.loads(data); description=f'JSON elements={len(parsed.get("elements",[]))}'
            except json.JSONDecodeError: description='not JSON '+repr(data[:1200])
            print(endpoint,'status=',response.status,'type=',response.headers.get('Content-Type'),description,flush=True)
    except (urllib.error.URLError,TimeoutError) as e:
        print(endpoint,type(e).__name__,str(e)[:160],flush=True)
