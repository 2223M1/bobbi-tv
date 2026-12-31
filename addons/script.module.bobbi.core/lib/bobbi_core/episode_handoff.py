"""Private in-process episode transitions. No Kodi imports or serialized control fields.

The owner snapshots the current media once. One worker owns its reply until
join; no resolver mutates the playing request or copies a command to its child.
"""
from copy import deepcopy
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal, Protocol

if TYPE_CHECKING:
    from .next_episode_summary import NextResolution


@dataclass(frozen=True, slots=True, repr=False)
class EpisodeIntent:
    final: bool = False
    direction: int | None = None
    same_pack: bool = False
    advance_request: str | None = None
    video: dict | None = None
    direct: dict | None = None
    identity: str | None = None

    def __post_init__(self):
        if (self.direction is not None and (type(self.direction) is not int or self.direction not in (-1, 1))
                or type(self.final) is not bool or type(self.same_pack) is not bool or self.final and self.same_pack):
            raise ValueError('Invalid episode direction or phase')

    @property
    def step(self):
        return self.direction or 1


@dataclass(frozen=True, slots=True, repr=False)
class EpisodeProof:
    """Preview and transport evidence cannot be minted by a registered ListItem."""
    transport: Literal['direct', 'directory', 'server', 'magnet', 'bt', '115', 'media'] = 'media'
    recheck: bool = False
    cloud: Literal['none', 'pending', 'verified'] = 'none'
    selected: dict | None = None

    @property
    def verified(self):
        return self.cloud == 'verified'

    def needs_lookup(self, final):
        return self.transport == 'bt' or final and self.recheck


@dataclass(slots=True, repr=False)
class EpisodeReply:
    order: list | None = None
    failure: 'NextResolution | None' = None
    proof: EpisodeProof = field(default_factory=EpisodeProof)
    caption: dict | None = None

    def reject(self, result):
        self.failure = result
        if result.outcome == 'confirmed_end' and result.detail != 'first_episode':
            self.order = []


@dataclass(frozen=True, slots=True, repr=False)
class EpisodeHandoff:
    """Non-serializable request. Supplied media never decides direction or proof."""
    media: dict
    intent: EpisodeIntent = field(default_factory=EpisodeIntent)
    reply: EpisodeReply = field(default_factory=EpisodeReply)

    @classmethod
    def start(cls, media, **intent):
        return cls(deepcopy(media), EpisodeIntent(**deepcopy(intent)))

    @classmethod
    def lookup(cls, source):
        # A direct adapter call with plain media means a forward preview.
        return source if isinstance(source, cls) else cls.start(source)

    @classmethod
    def from_playback(cls, media, *, final, direction, advance_request, prefetch,
                      candidate, proof, returning, identify):
        video = direct = identity = None
        if final:
            pending = candidate if candidate and direction != -1 else {}
            if isinstance(pending.get('video_context'), dict):
                video = pending['video_context']
            if proof.transport == 'direct' and pending:
                direct = pending['direct_source']
            if returning and direction == returning[0]:
                identity = returning[1]
            elif pending.get('_folder_series') or isinstance(pending.get('_owned_source'), dict):
                identity = identify(pending)
        return cls.start(media, final=final, direction=direction, same_pack=not final and not prefetch,
                         advance_request=advance_request, video=video, direct=direct, identity=identity)


class _TrackController(Protocol):
    def finish(self) -> None: ...
    def observe(self, owner, row) -> None: ...


@dataclass(slots=True, eq=False, repr=False)
class EpisodeTracks:
    context: dict = field(default_factory=dict)
    candidate: dict | None = None
    controller: _TrackController | None = None
    opening: dict = field(default_factory=dict)
    pending: dict = field(default_factory=dict)
    precise: dict = field(default_factory=dict)
    replacement: tuple[str, dict] | None = None
    personal: dict | None = None
    observation: dict | None = None
    sequence: int = 0
    manual_audio: bool = False
    manual_subtitle: bool = False

    def manual_choice(self, kind):
        self.pending.pop(kind, None)
        if kind == 'audio':
            self.manual_audio = True
        elif kind == 'subtitle':
            self.manual_subtitle = True
            if self.controller:
                self.controller.finish()

    def remember(self, episode, kind, key):
        self.precise[episode] = self.precise.pop(episode, {})
        self.precise[episode][kind] = key
        if len(self.precise) > 8:
            del self.precise[next(iter(self.precise))]

    def record(self, kind, key, epoch):
        if self.personal is None:
            self.personal = dict(epoch=epoch)
        self.personal[kind] = key

    def history_cursor(self, data):
        return dict(data, _file_history_sequence=self.sequence)

    def history(self, data):
        """Project the existing file-history wire format only for the writer."""
        result = deepcopy(data)
        if result.get('_pan_file'):
            self.sequence += 1
            result['_file_history_sequence'] = self.sequence
            if self.observation is not None:
                result['_file_start_observation'] = deepcopy(self.observation)
            if self.personal:
                result['_file_track_choices'] = deepcopy(self.personal)
        return result
