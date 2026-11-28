import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory, gettempdir
from urllib.parse import urljoin, urlsplit, urlunsplit

class VideoError(RuntimeError):
    pass


MEDIA_EN = (r"(?:video(?:\s+(?:clip|recording|lecture))?|clip|film|movie|footage|documentary|lecture)"
            r"\b(?!\s+(?:card|codec|game|editing|compression|format|notes?)\b)")
MEDIA_RU = (r"(?:видео(?:ролик\w*|лекци\w*|запис\w*|фрагмент\w*)?|ролик\w*|фильм\w*|"
            r"кинофрагмент\w*|лекци\w*|запис[ьи]\s+лекци\w*)"
            r"\b(?!\s*(?:карт|кодек|игр|монтаж))")
NEARBY_WORDS = r"(?:[\s:«»\"'\u2013\u2014-]+[^\W\d_]+){0,5}?[\s:«»\"'\u2013\u2014-]+"
VIDEO_REFERENCE = re.compile(
    rf"\b(?:watch(?:ed|ing)?|view(?:ed|ing)?|review|re[- ]?watch|see|play|check out|look at|go through|listen to)"
    rf"{NEARBY_WORDS}{MEDIA_EN}|"
    rf"\b(?:in|from|according to|based on|after watching|after viewing)\s+"
    rf"(?:(?:the|this|a|an|recorded|given|following|assigned)\s+){{0,4}}{MEDIA_EN}|"
    rf"\b(?:(?:по|из|в|на)\s+(?:(?:материалам|содержанию|этого|этой|данного|данной)\s+){{0,2}}|"
    rf"(?:ознаком\w*|(?:по|про|пере)?смотр(?:ите|еть|им|ели|и)|(?:про|по)?слуш(?:айте|ать|али|ай)|"
    rf"изуч(?:ите|ить)|включ(?:ите|ить)|взгляните на|после (?:просмотра|прослушивания))"
    rf"{NEARBY_WORDS}){MEDIA_RU}",
    re.I,
)
VIDEO_TITLE = re.compile(r"\b(?:видеозадани\w*|видеотест\w*|video (?:quiz|comprehension|assignment)|по видео)\b", re.I)
AUDIO_REFERENCE = re.compile(
    r"\b(?:(?:in|from|based on|according to) (?:the |this |an? )?(?:audio recording|recording|audio)"
    r"|listen to (?:the |an? )?(?:audio|recording|conversation|interview|dialogue|speaker|track)"
    r"|listen and (?:answer|complete|choose|decide|tick|match|fill)"
    r"|аудиозапис\w*|прослуша(?:йте|ть)|послуша(?:йте|ть)|по записи)\b",
    re.I,
)
VIDEO_FILE = re.compile(r"\.(?:mp4|webm|mkv|mov|m4v|avi|ogv)$", re.I)
VIDEO_HOSTS = ("youtube.com", "youtu.be", "youtube-nocookie.com", "vimeo.com", "rutube.ru",
               "vkvideo.ru", "kinescope.io", "dzen.ru")
MAX_MEDIA_SIZE = 256 * 1024 * 1024
INTRO_TEXT = ".quizintro, #intro, [data-region='quiz-intro'], .activity-description"
VIDEO_PLAYERS = "video, .mediaplugin_video, .mediaplugin_youtube, .mediaplugin_vimeo"
VideoSources = tuple[str | Path, ...]


def safe_url(url):
    info = urlsplit(url)
    return info.scheme in {"https", "http"} and bool(info.hostname) and not (info.username or info.password)


def video_host(url):
    host = urlsplit(url).hostname or ""
    return any(host == allowed or host.endswith("." + allowed) for allowed in VIDEO_HOSTS)


@dataclass
class VideoScope:
    present: bool = False
    hint: bool = False
    sources: dict[str, None] = field(default_factory=dict)


@dataclass
class PageVideo:
    shared: VideoScope = field(default_factory=VideoScope)
    questions: dict[int, VideoScope] = field(default_factory=dict)
    descriptions: dict[int, VideoScope] = field(default_factory=dict)


@dataclass
class QuizVideo:
    local_file: Path | None = None
    intro: VideoScope = field(default_factory=VideoScope)
    pages: dict[str, PageVideo] = field(default_factory=dict)
    transcripts: dict[str | Path, str] = field(default_factory=dict)

    def observe(self, page, *, number=None, title=""):
        media = page.locator("#region-main").evaluate_all(
            """(roots, {players, introText}) => roots.map(root => {
                const questions = Array.from(root.querySelectorAll('#responseform .que'));
                const positions = new Map(questions.map((question, index) => [question, index + 1]));
                const descriptions = questions.flatMap((question, index) => {
                    if (!question.classList.contains('description')) return [];
                    const text = question.querySelector('.qtext')?.innerText || '';
                    return [[index + 1, text]];
                });
                const selector = players + ', iframe, a[href], object[data], embed';
                const items = Array.from(root.querySelectorAll(selector), node => {
                    const native = node.matches('video');
                    const values = [node.currentSrc, node.getAttribute('src'), node.getAttribute('data-src'),
                        node.getAttribute('href'), node.getAttribute('data')];
                    if (native) for (const source of node.querySelectorAll('source')) {
                        values.push(source.getAttribute('src'), source.getAttribute('data-src'));
                    }
                    const urls = values.flatMap(value => {
                        if (!value?.trim()) return [];
                        try { return [new URL(value, node.baseURI).href]; }
                        catch { return []; }
                    });
                    return {
                        position: positions.get(node.closest('.que')) || 0,
                        native,
                        player: node.matches(players),
                        mime: (node.getAttribute('type') || '').trim().toLowerCase(),
                        urls
                    };
                });
                return {
                    items,
                    descriptions,
                    intro: introText ? Array.from(root.querySelectorAll(introText), node => node.innerText) : []
                };
            })""",
            {"players": VIDEO_PLAYERS, "introText": INTRO_TEXT if number is None else None},
        )
        scope = PageVideo()
        for root in media:
            if number is None:
                scope.shared.hint |= any(VIDEO_REFERENCE.search(text) for text in root["intro"])
            for position, text in root["descriptions"]:
                scope.descriptions[position] = VideoScope(hint=bool(VIDEO_REFERENCE.search(text)))
            for item in root["items"]:
                position = item["position"]
                if not position:
                    target = scope.shared
                elif position in scope.descriptions:
                    target = scope.descriptions[position]
                else:
                    target = scope.questions.setdefault(position, VideoScope())
                self._add_media(target, item)
        if number is None:
            scope.shared.hint |= bool(VIDEO_TITLE.search(title))
            self.intro = scope.shared
        else:
            self.pages[number] = scope

    @staticmethod
    def _add_media(scope, item):
        video_type = item["mime"].startswith("video/")
        scope.present |= item["player"] or video_type
        for url in item["urls"]:
            parts = urlsplit(url)
            direct = bool(VIDEO_FILE.search(parts.path))
            hosted = video_host(url)
            scope.present |= direct or hosted
            if (direct or video_type or item["native"]) and not hosted and safe_url(url) and (
                not parts.path.lower().endswith((".m3u8", ".mpd"))
            ):
                scope.sources.setdefault(urlunsplit(parts._replace(fragment="")), None)
                if item["native"]:
                    # A single player can offer alternate encodings of the same clip.
                    break

    def _scoped_sources(self, scope, *, linked):
        sources = tuple(scope.sources)
        if linked and sources:
            return sources
        if len(sources) > 1:
            return None
        if self.local_file is not None:
            other_videos = any(
                other.present and other is not scope and (not sources or tuple(other.sources) != sources)
                for page in self.pages.values()
                for other in (page.shared, *page.questions.values(), *page.descriptions.values())
            )
            same_intro = self.intro is scope or (bool(sources) and tuple(self.intro.sources) == sources)
            if not other_videos and (not self.intro.present or same_intro):
                return (self.local_file,)
        return sources or None

    def sources_for(self, number, position, text) -> VideoSources | None:
        """Return an empty tuple for a text-only essay or None for unresolved video."""
        page = self.pages[number]
        own = page.questions.get(position)
        if own and own.present:
            return self._scoped_sources(own, linked=True)
        group = next(
            (scope for index, scope in reversed(page.descriptions.items()) if index < position),
            None,
        )
        if group and group.present:
            return self._scoped_sources(group, linked=True)
        for scope in (page.shared, self.intro):
            if scope.present:
                return self._scoped_sources(scope, linked=False)

        # A single shared clip on another page can belong to this quiz's earlier essay.
        common = {
            tuple(scope.sources): scope
            for other_number, other_page in self.pages.items() if other_number != number
            for scope in (other_page.shared, *other_page.descriptions.values()) if scope.present
        }
        hint = bool(VIDEO_REFERENCE.search(text) or self.intro.hint or (group and group.hint))
        if len(common) == 1 and (group is None or hint):
            return self._scoped_sources(next(iter(common.values())), linked=False)
        if self.local_file is not None and not common:
            return (self.local_file,)
        return None if hint else ()

    def transcript(self, page, whisper, sources):
        for source in sources:
            if source not in self.transcripts:
                self.transcripts[source] = whisper.transcribe(page, source)
        return "\n\n".join(self.transcripts[source] for source in sources)


class WhisperTranscriber:
    def __init__(self, model="base"):
        self.model_name = model
        self.model = None

    def transcribe(self, page, source):
        try:
            if isinstance(source, Path):
                return self.read_audio(source)
            with TemporaryDirectory(prefix="moodle-whisper-") as folder:
                media_path = Path(folder) / "media"
                self.download(page, source, media_path)
                return self.read_audio(media_path)
        except VideoError:
            raise
        except Exception as exc:
            raise VideoError(f"Whisper не смог извлечь речь ({type(exc).__name__}).") from None

    def read_audio(self, source):
        if self.model is None:
            from faster_whisper import WhisperModel

            default_cache = Path(os.getenv("LOCALAPPDATA") or gettempdir()) / "PolytechMoodleBot" / "whisper"
            cache = os.getenv("MOODLE_WHISPER_CACHE") or str(default_cache)
            self.model = WhisperModel(self.model_name, device="cpu", compute_type="int8", download_root=cache)
        segments, _ = self.model.transcribe(str(source), beam_size=3)
        result = " ".join(segment.text.strip() for segment in segments).strip()
        if not result:
            raise VideoError("Whisper не нашёл распознаваемой речи в видео.")
        return result

    @staticmethod
    def download(page, url, destination):
        site = urlsplit(page.url)
        for _ in range(5):
            location = urlsplit(url)
            if not safe_url(url) or (location.scheme == "http" and (site.scheme, site.netloc) != ("http", location.netloc)):
                raise VideoError("У видео неподдерживаемый адрес.")
            response = page.context.request.get(url, timeout=60_000, max_redirects=0)
            try:
                if response.status in {301, 302, 303, 307, 308} and response.headers.get("location"):
                    url = urljoin(url, response.headers["location"])
                    continue
                content_type = response.headers.get("content-type", "").split(";", 1)[0].lower()
                is_media = content_type.startswith(("video/", "audio/")) or content_type == "application/octet-stream"
                if not response.ok or not is_media:
                    raise VideoError("Ссылка не вернула доступный видеофайл. Укажите локальный файл через --video-file.")
                size = response.headers.get("content-length", "")
                if size.isdigit() and int(size) > MAX_MEDIA_SIZE:
                    raise VideoError("Видео больше 256 МБ. Укажите локальный файл через --video-file.")
                data = response.body()
                if not data or len(data) > MAX_MEDIA_SIZE:
                    raise VideoError("Видео пустое или больше 256 МБ.")
                destination.write_bytes(data)
                return
            finally:
                response.dispose()
        raise VideoError("Ссылка на видео перенаправляет слишком много раз.")
