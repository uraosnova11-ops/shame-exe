"""One real free-plan search and site inspection; requires a private CI secret."""
import os
import sys
import tempfile

if not os.environ.get('LINIYA_TAVILY_KEY'):
    sys.exit('Set the repository secret TAVILY_API_KEY first; no live search was run.')

os.environ['YURI_DATA_DIR']=tempfile.mkdtemp(prefix='liniya-tavily-live-')
import app
import discovery_tavily

app.init()
discovery_tavily.MAX_QUERIES=20
discovery_tavily.search_companies(os.environ['LINIYA_TAVILY_KEY'],1)
s=app.SEARCH_STATE
print(f"Real queries: {s['queries']}; candidates viewed: {s['viewed']}; sites checked: {s['checked']}; verified leads: {s['matched']}")
with app.db() as c:
    for row in c.execute("SELECT name,address,website,analysis FROM companies WHERE source='tavily'"):
        # Report only non-secret evidence, never API payloads or credentials.
        print(row['name'],row['address'],row['website'],row['analysis'])
if s['matched']<1:
    sys.exit('No verified lead in this bounded live run: '+s['message'])
