"""Independent entry point: this directory must never provide movie metadata."""
import sys
import xbmcgui
import xbmcplugin

handle = int(sys.argv[1])
xbmcplugin.addDirectoryItem(handle, '', xbmcgui.ListItem(label='Video entry point'), False)
xbmcplugin.endOfDirectory(handle)
