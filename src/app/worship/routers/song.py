from typing import List, Literal, Optional

from fastapi import status, Depends, HTTPException, UploadFile, APIRouter, Request, Response, Query
from fastapi.security import OAuth2PasswordBearer
from fastapi_pagination import Params, Page

from src.app.access.service import scopes_for
from src.app.media.models.media import ViewMediaItem
from src.app.worship.models.songs import ViewSong, CreateAuthor, ViewAuthor, CreateSong, SongClassificationUpdate, ClassificationKind, SongLabelCount

from src.app.worship.services.songService import SongService, NoSongException, SongWithThatCodeExists, \
    NoAuthorException, RequiredColumnsNotPresentException
from src.app.worship.services.service_song_suggestions import ServiceSongFocus, SuggestedSong, lyric_focus_terms, rank_service_songs
from src.app.worship.services.lyric_search import MAX_QUERY, MAX_TERMS
from src.app.worship.services.lyric_index import normalize
from src.app.worship.services.sheetService import SheetService, NoSongException as NSException, NoSheetException
from src.app.users.models.user import User
from src.app.users.routers.login import get_current_user
from src.app.users.services.authService import AuthService

router = APIRouter(tags=['Songs'])
_optional_song_token = OAuth2PasswordBearer(tokenUrl='login', auto_error=False)

def _may_see_sheet_records(request: Request, song_service: SongService) -> bool:
    actor = getattr(request.state, "access_actor", None)
    return actor is not None and "global" in scopes_for(song_service.song_DAO.db, actor.person_id, "song_sheets.view", user_id=actor.user_id)


@router.get('/song/{id}', response_model=ViewSong)
def get_song(id: int, request: Request, song_service: SongService = Depends(SongService)):
    try:
        song = song_service.get_song_by_id(id)
        if song is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="The song does not exist")
        return song if _may_see_sheet_records(request, song_service) else song.model_copy(update={"sheets": None})
    except NoSongException as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Song with that id does not exist")

@router.get('/songs', response_model=Page[ViewSong])
def get_songs(response: Response, request: Request, page: int = 1, page_size: int = 10, search: Optional[str] = None,
              sort_by: Optional[Literal["code", "name", "song_key", "ccli_number", "last_used", "next_scheduled",
                                        "services_last_3_months", "relevance"]] = None,
              search_scope: Literal["library", "lyrics", "combined"] = "library",
              sort_direction: Literal["asc", "desc"] = "asc",
              classification_kind: Optional[ClassificationKind] = None,
              classification_label: Optional[str] = Query(None, min_length=1, max_length=100),
              song_service: SongService = Depends(SongService),
              token: Optional[str] = Depends(_optional_song_token),
              auth_service: AuthService = Depends(AuthService)):
    """Sort before pagination; lyric and combined queries default to strongest matches first."""
    sort_by = sort_by or ("relevance" if search_scope in {"lyrics", "combined"} else "code")
    if search_scope in {"lyrics", "combined"} or sort_by in {"last_used", "next_scheduled", "services_last_3_months"}:
        # Even ordered IDs would reveal planning history, which is authenticated.
        if not token:
            raise HTTPException(status_code=401, detail="Not authenticated",
                                headers={"WWW-Authenticate": "Bearer"})
        get_current_user(token, auth_service)
        response.headers["Cache-Control"] = "private, no-store"
    if search_scope == "lyrics" and (len(search or "") > MAX_QUERY or len(normalize(search or "").split()) > MAX_TERMS):
        raise HTTPException(status_code=422, detail=f"Search lyrics with up to {MAX_TERMS} words and {MAX_QUERY} characters.")
    if bool(classification_kind) != bool(classification_label and classification_label.strip()):
        raise HTTPException(status_code=422, detail="Provide both a classification kind and label.")
    params = Params(page=max(page, 1), size=min(max(page_size, 1), 100))
    result = song_service.get_all_songs(
        params, search=search, sort_by=sort_by, sort_direction=sort_direction, search_scope=search_scope,
        classification_kind=classification_kind,
        classification_label=classification_label.strip() if classification_label else None,
    )

    if isinstance(result, Page) and not _may_see_sheet_records(request, song_service):
        return result.model_copy(update={"items": [song.model_copy(update={"sheets": None}) for song in result.items]})
    return result

@router.post('/songs/service-suggestions', response_model=list[SuggestedSong])
def suggest_songs_for_service(focus: ServiceSongFocus, response: Response,
                              song_service: SongService = Depends(SongService),
                              current_user: User = Depends(get_current_user)):
    response.headers["Cache-Control"] = "private, no-store"
    if not any(value.strip() for value in (focus.theme, focus.sermon_title, focus.passage)):
        return []
    dao = song_service.song_DAO
    scores = dao.service_lyric_scores(lyric_focus_terms(focus), focus.exclude_song_ids)
    return rank_service_songs(dao.get_service_song_candidates(), focus, lyric_scores=scores)


@router.post('/song', response_model=ViewSong)
def create_song(song: CreateSong, song_service: SongService = Depends(SongService)):
    try:
        return song_service.create_song(song)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except SongWithThatCodeExists as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except NoAuthorException as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Author with that id does not exist")

@router.put('/song/{id}', response_model=ViewSong)
def update_song(id: int, song: CreateSong, song_service: SongService = Depends(SongService),
                  current_user: User = Depends(get_current_user)):
    try:
        return song_service.update_song(id, song)
    except NoAuthorException as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Author with that id does not exist")
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))


@router.get('/songs/classification-cloud', response_model=list[SongLabelCount])
def classification_cloud(kind: ClassificationKind, response: Response,
                         song_service: SongService = Depends(SongService),
                         current_user: User = Depends(get_current_user)):
    response.headers["Cache-Control"] = "private, no-store"
    return [SongLabelCount(label=label, count=count)
            for label, count in song_service.song_DAO.classification_label_counts(kind)]


@router.get('/songs/classification-suggestions', response_model=List[str])
def suggest_classification_labels(kind: Literal["themes", "tags"], q: str = Query("", max_length=100),
                                  song_service: SongService = Depends(SongService),
                                  current_user: User = Depends(get_current_user)):
    return song_service.suggest_classification_labels(kind, q)


@router.put('/song/{id}/classification', response_model=ViewSong)
def update_classification(id: int, classification: SongClassificationUpdate,
                          song_service: SongService = Depends(SongService),
                          current_user: User = Depends(get_current_user)):
    try:
        return song_service.update_classification(id, classification)
    except NoSongException as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post('/song_sheet', response_model=ViewSong)
def upload_song_sheet(song_id: int, type: str, sheet_key: str,  file: UploadFile, sheet_service : SheetService = Depends(SheetService),
                  current_user: User = Depends(get_current_user)):
    try:
        song_sheet_response = sheet_service.upload_song_sheet(song_id, type, sheet_key, file);
        return song_sheet_response;
    except NSException as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Song with that id does not exist")

@router.put('/song_sheet', response_model=ViewSong)
def update_song_sheet(song_id: int, type: str, sheet_key: str,  file: UploadFile, sheet_service : SheetService = Depends(SheetService),
                  current_user: User = Depends(get_current_user)):
    try:
        song_sheet_response = sheet_service.update_song_sheet(song_id, type, sheet_key, file);
        return song_sheet_response;
    except NoSongException as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Song with that id does not exist")
    except NoSheetException as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Sheet with that song id does not exist. Post to create a new one")

#endpoint to get a sheet by song id, for a given type and given song key unless key not provided use song_key of song
@router.get('/song_sheet/{song_id}/{type}/{sheet_key}')
def get_song_sheet(song_id: int, type: str, sheet_key: str = None, sheet_service: SheetService = Depends(SheetService),
                   current_user: User = Depends(get_current_user)):
    try:
        sheet = sheet_service.get_song_sheet(song_id, type, sheet_key)
        if sheet is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="The sheet does not exist")
        return sheet
    except NSException as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Song with that id does not exist")

#endpoint to get a sheet by song id, for a given type and given song key unless key not provided use song_key of song
@router.get('/song_sheet/{song_id}/{type}')
def get_song_sheet(song_id: int, type: str, sheet_service: SheetService = Depends(SheetService),
                   current_user: User = Depends(get_current_user)):
    try:
        sheet = sheet_service.get_song_sheet(song_id, type, None)
        if sheet is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="The sheet does not exist")
        return sheet
    except NSException as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Song with that id does not exist")

#get all sheet types
@router.get('/sheet_types', response_model=List[str])
def get_sheet_types(sheet_service : SheetService = Depends(SheetService)):
    return sheet_service.get_sheet_types()

#add author
@router.post('/author', response_model=ViewAuthor)
def create_author(author: CreateAuthor, song_service: SongService = Depends(SongService),
                  current_user: User = Depends(get_current_user)):
    try:
        return song_service.create_author(author)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))

#update author
@router.put('/author/{id}', response_model=ViewAuthor)
def update_author(id: int, author: CreateAuthor, song_service: SongService = Depends(SongService),
                  current_user: User = Depends(get_current_user)):
    try:
        return song_service.update_author(id, author)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))

# get author by id
@router.get('/author/{id}', response_model=ViewAuthor)
def get_author(id: int, song_service: SongService = Depends(SongService)):
    author = song_service.get_author_by_id(id)
    if author is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="The author does not exist")
    return author

#get all authors
@router.get('/authors', response_model=List[ViewAuthor])
def get_authors(song_service: SongService = Depends(SongService)):
    return song_service.get_all_authors()

#upload songs from
@router.post('/upload_songs', response_model=str)
def upload_songs(file: UploadFile, song_service: SongService = Depends(SongService),
                  current_user: User = Depends(get_current_user)):
    try:
        return song_service.upload_songs(file, False)
    except RequiredColumnsNotPresentException as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))

#export songs to excel
@router.get('/export_songs')
def export_songs(song_service: SongService = Depends(SongService),
                 current_user: User = Depends(get_current_user)):
    return song_service.export_songs_as_xlsx()
