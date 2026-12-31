"""Reuse the player's inspected Chinese subtitles in the existing manual picker."""
from bobbi_core.subtitle_candidates import AssrtCandidates, LookupStopped, normalized
from bobbi_platform.online_subtitles import find_chinese


class SharedSearch:
    shared_search = True

    def __init__(self, profile, root, current, catalog=None):
        self.source = AssrtCandidates(None, profile / 'subtitle-cache283',
                                      token_file=profile / 'assrt-token', current=current)
        self.root = root
        self.catalog = catalog
        self.match = None

    def search(self, context, deadline, cancelled):
        self.match = None
        query = dict(context, _manual_search=True, mode='series' if context['mode'] == 'tv' else 'movie')
        hint = self.catalog
        if (not isinstance(hint, dict) or hint.get('mode') != query['mode']
                or type(hint.get('tmdb')) is not int or hint['tmdb'] != query.get('tmdb')):
            hint = {}
        names = hint.get('aliases')
        aliases = tuple(name for name in names[:16] if isinstance(name, str) and 2 <= len(name) <= 128
                        and name.isprintable() and '://' not in name) if isinstance(names, list) else ()
        if context.get('_manual_query'):
            query['title'] = context['_manual_query']
            query['year'] = context.get('year') or context.get('_query_year')
            if normalized(query['title']) not in {normalized(name) for name in (context['title'], *aliases)}:
                aliases = ()
        try:
            found = find_chinese(self.source, query, deadline, cancelled, root=self.root,
                                 imdb_hint=hint.get('imdb'), public_aliases=aliases)
        except LookupStopped as error:
            if str(error) in {'NO_MATCHED_CHINESE_TEXT', 'MATCHED_SUBTITLE_UNAVAILABLE'}:
                return []
            raise
        info = found.get('source') or {}
        self.match = dict(title=info.get('filename') or info.get('title') or context['title'],
                          language='ze' if found.get('bilingual') else 'zh')
        self.result = dict(found['file'], bilingual=found.get('bilingual') is True,
                           sync_verified=False, cached=True)
        return [self.match]

    def download(self, choice, context, deadline, cancelled, root):
        self.source.guard(deadline, cancelled)
        if choice is not self.match or root != self.root:
            raise ValueError('DOWNLOAD_DESCRIPTOR_INVALID')
        return self.result
