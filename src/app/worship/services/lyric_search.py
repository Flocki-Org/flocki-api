"""PostgreSQL-only lyric ranking; never select or return lyric text."""
from sqlalchemy import String, and_, case, column, func, literal_column, or_, select, table

from src.app.worship.models.database.models import Sheet
from src.app.worship.services.lyric_index import normalize

INDEX = table("song_lyric_index", column("sheet_id"), column("media_item_id"),
              column("indexed_text", String), column("document"), column("outcome"), schema="flocki_lyrics")
ENGLISH = literal_column("'english'::regconfig")
# Deliberately narrow: don't equate broad theological concepts such as grace and mercy.
FAMILIES = (
    ("righteous", "righteousness", "righteously"),
    ("redeem", "redeemed", "redeemer", "redemption"),
    ("justify", "justified", "justification"),
    ("sanctify", "sanctified", "sanctification"),
    ("glorify", "glorified", "glorification"),
    ("reconcile", "reconciled", "reconciliation"),
    ("favour", "favor"),
    ("forgive", "forgiven", "forgiveness", "forgave", "pardon", "pardoned"),
    ("save", "saved", "savior", "saviour", "salvation"),
    ("resurrect", "resurrected", "resurrection", "risen"),
)
RELATED = {word: group for group in FAMILIES for word in group}
STOP_WORDS = set("a an the and or but to for of in on at is are was were be been it its "
                 "i we you our your he she they his her as with by that this from".split())
MAX_TERMS = 12
MAX_QUERY = 180


def ranked_lyrics(query: str):
    phrase = normalize(query)
    words = phrase.split()
    if not words or len(words) > MAX_TERMS:
        return None
    quoted = len(query) > 1 and query.startswith('"') and query.endswith('"')
    idx = INDEX.c
    exact_phrase = idx.indexed_text.like(f"% {phrase} %")

    def stemmed(term):
        ts = func.plainto_tsquery(ENGLISH, term)
        return and_(func.numnode(ts) > 0, idx.document.op("@@")(ts))

    scores = []
    matches = []
    for word in list(dict.fromkeys(word for word in words if word not in STOP_WORDS)) or words:
        exact = idx.indexed_text.like(f"% {word} %")
        direct = or_(exact, stemmed(word))
        related = [stemmed(variant) for variant in RELATED.get(word, ()) if variant != word]
        similar = []
        if len(word) >= 4:
            # Indexable operator first; strict similarity avoids matching word fragments.
            similar.append(and_(
                idx.indexed_text.op("%>>")(word),
                func.strict_word_similarity(word, idx.indexed_text) >= 0.50,
            ))
        matches.append(or_(direct, *related, *similar))
        tiers = [(exact, 5), (direct, 4)]
        if related:
            tiers.append((or_(*related), 2))
        if similar:
            tiers.append((similar[0], 1))
        scores.append(case(*tiers, else_=0))
    score = case((exact_phrase, 100), else_=0) + sum(scores)
    return (select(Sheet.song_id, func.max(score).label("lyric_rank"))
            .select_from(INDEX.join(Sheet, and_(Sheet.id == idx.sheet_id, Sheet.media_item_id == idx.media_item_id)))
            .where(Sheet.type == "LYRICS", idx.outcome == literal_column("'ready'"),
                   exact_phrase if quoted else or_(exact_phrase, and_(*matches)))
            .group_by(Sheet.song_id).subquery())
