"""Remote editor and display of profile-owned Home sections; no media resolution here."""
from urllib.parse import urlencode
from .sections import HomeSections, LAYOUTS, default_layout
from .companion_search import _rpc, _text, BASE
from .video_addons import inventory


def _dialog():
    import xbmcgui
    return xbmcgui.Dialog()


def _choose(title, labels, current=0):
    if not labels:
        return None
    idx=_dialog().select(title, labels, preselect=max(0,min(len(labels)-1,current)))
    return idx if 0<=idx<len(labels) else None


def _choices(title, pairs, current=0):
    idx=_choose(title,[label for _,label in pairs],current)
    return pairs[idx][0] if idx is not None else None


def _name(title, default=''):
    return _dialog().input(title,defaultt=default).strip()


def _rail_choices():
    from bobbi_platform.home_rails_meta import HOME_RAIL_CONTENT, rail_title
    from bobbi_platform.i18n import current_locale
    english = current_locale() == 'en_gb'
    return [(('rail', key), rail_title(key, english=english)) for key in HOME_RAIL_CONTENT]


def _source_options(store,kind):
    if kind=='rail': opts=_rail_choices()
    elif kind=='view':
        from lib.db.catalog_views import CatalogViews
        opts=[(('view',r['id']),r['title']) for r in CatalogViews().snapshot()[1]['items']]
    elif kind=='library':
        from contextlib import closing
        from bobbi_platform.libraries import ProfileRegistryGate
        path=store.binding.root()/'libraries.sqlite3'
        opts=[]
        if path.is_file():
            with closing(ProfileRegistryGate.for_binding(store.binding).open(read_only=True, timeout=.2)) as db:
                opts=[(('library',r.id),r.name) for r in db.sources()]
    else:
        opts=[(('plugin',k),v.get('name') or k) for k,v in sorted(inventory(_rpc).items(),key=lambda p:p[1].get('name',p[0]).casefold())]
    return opts


def _reset_title(store, widget):
    kind, ref = widget['kind'], widget['ref']
    if kind == 'plugin':
        # A disabled installed plugin still has its real name. This does not open or enable it.
        addon = _rpc('Addons.GetAddonDetails', {'addonid': ref, 'properties': ['name']}).get('addon') or {}
        return addon['name'] if addon.get('addonid') == ref and addon.get('name') else widget['title']
    return dict(_source_options(store, kind)).get((kind, ref), widget['title'])


def _source(store):
    kind = _choices(_text(91900), [('rail',_text(91901)),('view',_text(91902)),('library',_text(91933)),('plugin',_text(91880))])
    if kind is None:return None
    opts = _source_options(store,kind)
    if not opts:
        _dialog().ok(_text(91900), _text(91903));return None
    i=_choose(_text(91900),[n for _,n in opts])
    return opts[i] if i is not None else None


def _layout(current='wide'):
    return _choices(_text(91904),[(v,_text(91905+i)) for i,v in enumerate(LAYOUTS)],LAYOUTS.index(current))


def _options(store,snapshot,group,w=None):
    target=w or group;wid=w and w['id']
    ops=([('layout',_text(91904))] if w else [('edit',_text(91908))])+[
        ('rename',_text(91909)),('up',_text(91910)),('down',_text(91911)),
        ('hide',_text(91913 if target['hidden'] else 91912)),('copy',_text(91914))]
    ops.append(('reset',_text(91963 if w else 91915)))
    ops.append(('delete',_text(91916)))
    op=_choices(target['title'],ops)
    if op is None:return
    if op=='edit':return editor(store,group['id'])
    values={}
    if op=='rename':
        values['title']=_name(_text(91909),target['title'])
        if not values['title']:return
    if op=='layout':
        values['layout']=_layout(target['layout'])
        if values['layout'] is None:return
    if op in ('reset','delete') and not _dialog().yesno(target['title'], _text((91964 if w else 91917) if op=='reset' else 91918)):
        return
    if op=='reset' and w:
        values['title']=_reset_title(store,w)
    store.change(snapshot,op,section=group['id'],widget=wid,**values)


def editor(store, section=None):
    last=0
    while store.binding.is_current():
        snapshot=store.snapshot();rows=snapshot[1]
        group=next((r for r in rows if r['id']==section),None)
        if section and not group:return
        kids=[r for r in rows if r['parent']==section]
        items=[(('group',r),r['title']+(' · '+_text(91919) if r['hidden'] else '')) for r in kids]
        if group:
            items += [(('widget',w),w['title']+(' · '+_text(91919) if w['hidden'] else '')) for w in group['widgets']]
            items.append((('addwidget',None),_text(91920)))
        if not group or group['parent'] is None:
            items.append((('addgroup',None),_text(91921 if not group else 91922)))
        i=_choose(group['title'] if group else _text(91895),[label for _,label in items],last)
        if i is None:return
        last=i; (op,target),_=items[i]
        try:
            if op=='group':_options(store,snapshot,target)
            elif op=='widget':_options(store,snapshot,group,target)
            elif op=='addgroup':
                name=_name(_text(91921))
                if name:store.change(snapshot,'section',title=name,parent=section)
            elif op=='addwidget':
                selected=_source(store)
                if selected:
                    (kind,ref),name=selected
                    layout=_layout(default_layout(kind,ref))
                    if layout:store.change(snapshot,'widget',section=section,title=name,kind=kind,ref=ref,layout=layout)
        except ValueError:
            if store.binding.is_current():_dialog().ok(_text(91895),_text(91923))


def manage(params):
    import xbmc
    store=HomeSections()
    try:editor(store,params.get('section') or None)
    finally:
        if store.binding.is_current():
            exists=any(r['parent'] is None and not r['hidden'] for r in store.snapshot()[1])
            xbmc.executebuiltin('Skin.SetBool(BobbiHasSections)' if exists else 'Skin.Reset(BobbiHasSections)')
            if xbmc.getCondVisibility('Window.IsActive(1199)'):
                refresh({})


def _publish(store,group,rows):
    import xbmcgui
    from .sections import SECTION_RAILS
    store.binding.require_current()
    home=xbmcgui.Window(10000)
    selected=home.getProperty('Bobbi.CustomSelected') if home.getProperty('Bobbi.CustomSection')==group['id'] else ''
    home.setProperty('Bobbi.CustomSection',group['id'])
    home.setProperty('Bobbi.CustomTitle',group['title'])
    home.setProperty('Bobbi.CustomParent',group['parent'] or '')
    home.setProperty('Bobbi.CustomChildren','1' if group['id'] and any(
        r['parent']==group['id'] and not r['hidden'] for r in rows) else '')
    from .sections import SLOTS
    visible=[w for w in group['widgets'] if not w['hidden']]
    plugins = {}
    if any(w['kind'] == 'plugin' for w in visible):
        try:
            plugins = inventory(_rpc)
        except (OSError, RuntimeError, ValueError):
            pass  # Other widgets can still open while Kodi's add-on inventory is unavailable.
    old_id=home.getProperty('Bobbi.CustomSlot'+selected+'.Id') if selected.isdigit() else ''
    chosen=next((str(i) for i,w in enumerate(visible,1) if w['id']==old_id),'1' if visible else '')
    home.setProperty('Bobbi.CustomSelected',chosen)
    for slot in range(SLOTS):
        prefix='Bobbi.CustomSlot%d.'%(slot+1)
        if slot>=len(visible):
            for k in ('Id','Title','Layout','Unavailable','StripPath','WallPath'):home.clearProperty(prefix+k)
            continue
        w=visible[slot];kind,ref=w['kind'],w['ref']
        if kind=='rail':path=SECTION_RAILS[ref]
        elif kind=='view':path=BASE+urlencode(dict(action='personal_catalog',mode='saved',view_id=ref))
        elif kind=='library':path='plugin://plugin.video.bobbi.library/?'+urlencode(dict(action='home_browse',source=ref))
        else:path=(BASE+urlencode(dict(action='bobbi_section_plugin',section=group['id'],widget=w['id'])) if ref in plugins else '')
        for k,v in [('Id',w['id']),('Title',w['title']),('Layout',w['layout']),
                    ('Unavailable','1' if kind=='plugin' and not path else ''),
                    ('StripPath','' if w['layout']=='wall' else path),
                    ('WallPath',path if w['layout']=='wall' else '')]:
            store.binding.require_current();home.setProperty(prefix+k,v)


def refresh(params):
    import xbmcgui
    store=HomeSections();home=xbmcgui.Window(10000);uid=home.getProperty('Bobbi.CustomSection')
    rows=store.snapshot()[1]
    group=next((r for r in rows if r['id']==uid and not r['hidden'] and
                (not r['parent'] or any(p['id']==r['parent'] and not p['hidden'] for p in rows))),None)
    if group:
        _publish(store,group,rows)
    else:
        _publish(store,{'id':'','title':_text(91895),'parent':None,'widgets':[]},rows)


def open_section(params):
    import xbmc, xbmcgui
    store=HomeSections();rows=store.snapshot()[1]
    parent=params.get('parent')
    if parent and not any(r['id']==parent and not r['hidden'] for r in rows):return
    if params.get('back')=='1':
        uid=xbmcgui.Window(10000).getProperty('Bobbi.CustomParent')
        group=next((r for r in rows if r['id']==uid and not r['hidden']),None)
        if group:
            _publish(store,group,rows)
            if xbmc.getCondVisibility('Window.IsActive(1199)'):
                has_children=any(r['parent']==group['id'] and not r['hidden'] for r in rows)
                xbmc.executebuiltin('SetFocus(9150)' if has_children else 'SetFocus(9100)')
        elif xbmc.getCondVisibility('Window.IsActive(1199)'):
            xbmc.executebuiltin('PreviousMenu')
        return
    opts=[r for r in rows if r['parent']==parent and not r['hidden']]
    if not opts:
        _dialog().ok(_text(91895),_text(91924));return
    idx=0 if len(opts)==1 else _choose(_text(91895),[r['title'] for r in opts])
    if idx is None:return
    store.binding.require_current()
    if rows!=store.snapshot()[1]:return
    _publish(store,opts[idx],rows)
    if not xbmc.getCondVisibility('Window.IsActive(1199)'):xbmc.executebuiltin('ActivateWindow(1199)')
    else:xbmc.executebuiltin('SetFocus(9100)')


def plugin_shortcut(params):
    import sys,xbmcgui,xbmcplugin
    store=HomeSections();rows=store.snapshot()[1];handle=int(sys.argv[1])
    for g in rows:
        if g['id']!=params.get('section') or g['hidden'] or (g['parent'] and
                not any(p['id']==g['parent'] and not p['hidden'] for p in rows)):continue
        w=next((w for w in g['widgets'] if w['id']==params.get('widget') and w['kind']=='plugin' and not w['hidden']),None)
        if w:
            current=inventory(_rpc).get(w['ref'])
            if current:
                store.binding.require_current()
                item=xbmcgui.ListItem(label=current.get('name') or w['ref'], offscreen=True)
                item.setArt({'thumb':current.get('thumbnail') or 'DefaultAddonVideo.png'})
                xbmcplugin.addDirectoryItem(handle,'plugin://'+w['ref']+'/',item,True)
    xbmcplugin.endOfDirectory(handle,cacheToDisc=False)
