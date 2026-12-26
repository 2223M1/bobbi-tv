"""Offline Kodi Python scraper. No NFO, account, network or shared state required."""
import sys
from urllib.parse import parse_qs

import xbmcgui
import xbmcplugin

handle = int(sys.argv[1])
args = parse_qs(sys.argv[2].lstrip('?'))
action = args.get('action', [''])[0]
if action == 'find':
    if args.get('title', [''])[0].casefold() == 'interstellar':
        entry = xbmcgui.ListItem(label='Interstellar (2014)')
        entry.setProperty('relevance', '1.0')
        xbmcplugin.addDirectoryItem(handle, 'qa-movie-2014', entry, True)
    xbmcplugin.endOfDirectory(handle)
elif action == 'getdetails' and args.get('url') == ['qa-movie-2014']:
    entry = xbmcgui.ListItem(label='Interstellar')
    info = entry.getVideoInfoTag()
    info.setMediaType('movie')
    info.setTitle('Interstellar')
    info.setYear(2014)
    info.setPlot('Bobbi offline scraper dispatch control.')
    info.setUniqueID('qa-2014', 'test', True)
    xbmcplugin.setResolvedUrl(handle, True, entry)
else:
    xbmcplugin.endOfDirectory(handle, succeeded=False)
