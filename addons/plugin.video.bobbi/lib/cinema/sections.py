"""User-authored subsections of Home. Only layout and typed source identities are persisted."""
from copy import deepcopy
from uuid import uuid4
import re

from bobbi_platform.home_rails_meta import HOME_RAIL_CONTENT, HOME_RAIL_SPECS
from .video_addons import valid_id

KEY = 'bobbi:home_sections'
LIMIT = 12
SLOTS = 8
LAYOUTS = ('wide', 'poster', 'wall')
UID = re.compile('[a-f0-9]{32}\\Z')

# A saved pre-merge section remains a valid server-only view. It must never
# invalidate the user's other sections or turn into a cross-account feed.
SECTION_RAILS = dict(HOME_RAIL_CONTENT, emby_resume='plugin://plugin.video.bobbi/?action=emby_rail&section=resume')


def default_layout(kind, ref):
    return next((layout for key, _, _, layout in HOME_RAIL_SPECS if kind == 'rail' and key == ref), 'wide')


def _title(s):
    if (not isinstance(s, str) or not s.strip() or len(s.strip()) > 80 or
            not s.isprintable() or '[' in s or ']' in s or '://' in s):
        raise ValueError('section_name')
    return s.strip()


def _source(kind, ref):
    if ((kind == 'rail' and isinstance(ref, str) and ref in SECTION_RAILS) or
        (kind in ('view','library') and isinstance(ref, str) and UID.fullmatch(ref)) or
        (kind == 'plugin' and valid_id(ref))):
        return kind, ref
    raise ValueError('section_source')


def validate(rows):
    if not isinstance(rows, list) or len(rows) > LIMIT:
        raise ValueError('section_limit')
    ids = set()
    roots = {r['id'] for r in rows if isinstance(r, dict) and isinstance(r.get('id'),str) and r.get('parent') is None}
    for r in rows:
        if (not isinstance(r, dict) or set(r) != {'id','title','parent','hidden','widgets'} or
                not isinstance(r['id'],str) or not UID.fullmatch(r['id']) or r['id'] in ids or _title(r['title']) != r['title'] or
                r['parent'] is not None and (not isinstance(r['parent'],str) or r['parent'] not in roots or r['parent'] == r['id']) or
                type(r['hidden']) is not bool or not isinstance(r['widgets'], list) or len(r['widgets']) > SLOTS):
            raise ValueError('section_invalid')
        ids.add(r['id'])
        for w in r['widgets']:
            if (not isinstance(w, dict) or set(w) != {'id','title','kind','ref','layout','hidden'} or
                not isinstance(w['id'],str) or not UID.fullmatch(w['id']) or w['id'] in ids or _title(w['title']) != w['title'] or
                w['layout'] not in LAYOUTS or type(w['hidden']) is not bool):
                raise ValueError('widget_invalid')
            ids.add(w['id'])
            _source(w['kind'], w['ref'])
    return rows


def edit(rows, cmd, *, section=None, widget=None, title=None, kind=None, ref=None, layout='wide', parent=None):
    """Operate on a snapshot; bound the tree to a root and one level of submenus."""
    rows = deepcopy(validate(rows))
    sid = lambda: uuid4().hex
    group = next((r for r in rows if r['id']==section), None)
    if cmd=='section':
        rows.append(dict(id=sid(),title=_title(title),parent=parent,hidden=False,widgets=[]))
    elif group is None:
        raise ValueError('section_changed')
    elif cmd=='widget':
        _source(kind,ref)
        group['widgets'].append(dict(id=sid(),title=_title(title),kind=kind,ref=ref,layout=layout,hidden=False))
    else:
        seq = rows if widget is None else group['widgets']
        target = group if widget is None else next((w for w in seq if w['id']==widget), None)
        if target is None:
            raise ValueError('section_changed')
        if cmd=='rename': target['title']=_title(title)
        elif cmd=='hide': target['hidden']=not target['hidden']
        elif cmd=='layout' and widget: target['layout']=layout
        elif cmd=='reset' and widget:
            target.update(title=_title(title or target['title']), hidden=False,
                          layout=default_layout(target['kind'], target['ref']))
        elif cmd=='reset' and widget is None: group['widgets']=[]
        elif cmd in ('up','down'):
            peers = [s for s in seq if widget is not None or s['parent']==target['parent']]
            i=peers.index(target);j=i+(-1 if cmd=='up' else 1)
            if 0<=j<len(peers):
                a,b=seq.index(target),seq.index(peers[j]);seq[a],seq[b]=seq[b],seq[a]
        elif cmd=='copy':
            def clone(original):
                copied=deepcopy(original);copied['id']=sid()
                for w in copied.get('widgets',[]):w['id']=sid()
                return copied
            copied=clone(target)
            children=[r for r in rows if r['parent']==target['id']] if widget is None else []
            seq.insert(seq.index(target)+1,copied)
            for child in children:
                dup=clone(child);dup['parent']=copied['id'];rows.append(dup)
        elif cmd=='delete':
            seq.remove(target)
            if widget is None: rows[:]=[r for r in rows if r['parent']!=target['id']]
        else: raise ValueError('section_action')
    return validate(rows)


class HomeSections:
    def __init__(self, binding=None, db=None):
        from bobbi_platform.paths import ProfileBinding
        self.binding = binding or ProfileBinding()
        if db is None:
            from lib.db.pickle_db import PickleDatabase
            db=PickleDatabase(profile_root=self.binding.root('plugin.video.bobbi'))
        self.db=db

    def snapshot(self):
        self.binding.require_current()
        raw=self.db.get_key_checked(KEY)
        self.binding.require_current()
        return raw,validate([] if raw is None else raw)

    def change(self,snapshot,cmd,**fields):
        self.binding.require_current()
        before,rows=snapshot
        after=edit(rows,cmd,**fields)
        self.binding.require_current()
        if not self.db.compare_and_set_key(KEY,before,after):
            raise ValueError('section_changed')
        self.binding.require_current()
        return after
