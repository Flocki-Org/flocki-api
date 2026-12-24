from datetime import datetime
from pathlib import Path
from shutil import copyfileobj
from uuid import uuid4

from fastapi import Depends
from starlette.responses import FileResponse, StreamingResponse

from src.app.config import settings
from src.app.media.daos.mediaDAO import MediaDAO


from src.app.media.factories.mediaFactory import MediaFactory
from src.app.media.models.database import models
from src.app.media.models.media import CreateMediaItem
from src.app.utils.fileUtils import FileUtils
from src.app.utils.s3Utils import S3Utils


class UnsupportedMediaItemStoreException(Exception):
    pass


class NoMediaItemException(Exception):
    def __init__(self, message):
        # Call the base class constructor with the parameters it needs
        super().__init__(message)
        self.message = message

    def get_message(self):
        return self.message


def display_media_type(content_type):
    # image/jpg is not a real media type, so browsers refuse to paint it.
    if content_type == "image/jpg":
        return "image/jpeg"
    return content_type


class MediaService:
    def __init__(self, media_DAO: MediaDAO = Depends(MediaDAO), media_factory: MediaFactory = Depends(MediaFactory)):
        self.media_DAO = media_DAO
        self.media_factory = media_factory
        self.s3Utils = S3Utils(region = settings.flocki_s3_region_name,
                               bucket_name = settings.flocki_s3_bucket_name,
                               access_key = settings.flocki_s3_access_key,
                               secret_access_key = settings.flocki_s3_secret_access_key)

    def get_media_item_by_id(self, id, as_attachment=True, *, allow_private=False) -> FileResponse:
        media_item = self.media_DAO.get_media_item_by_id(id)
        if media_item is None:
            raise NoMediaItemException("No media item with that ID")
        # Generic media URLs (including image and logo aliases) must never serve song sheets.
        # Classify PDFs by name/content type too, so replaced or unlinked sheets stay private.
        content_type = (media_item.content_type or "").partition(";")[0].strip().lower()
        private = (
            content_type == "application/pdf"
            or (media_item.filename or "").lower().endswith(".pdf")
            or bool(media_item.sheets)
        )
        if private and not allow_private:
            raise NoMediaItemException("No media item with that ID")
        if media_item.store == 'local':
            from src.app.tenancy.media import local_path_allowed

            path = local_path_allowed(media_item.address)
            if path is None:
                raise NoMediaItemException("No media item with that ID")
            file_rsp = FileResponse(
                str(path), media_type=display_media_type(media_item.content_type), filename=media_item.filename,
                content_disposition_type="attachment" if as_attachment else "inline",
            )
            if private or allow_private:
                file_rsp.headers["Cache-Control"] = "private, no-store"
            return file_rsp
        elif media_item.store == 's3':
            if(media_item is None):
                raise NoMediaItemException(f"No media item with the filename stored for the provided ID: {id}")
            #return StreamingResponse
            from src.app.tenancy.media import s3_object_allowed

            object_name = s3_object_allowed(media_item.filename)
            if object_name is None:
                raise NoMediaItemException("No media item with that ID")
            obj = self.s3Utils.get_file(object_name)
            #response = FileResponse(None, filename=media_item.filename, media_type=media_item.content_type, content_disposition_type="attachment")
            #file_obj = io.BytesIO(obj['Body'].read())

            # Get the content type of the object
            content_type = display_media_type(media_item.content_type)

            # Set the Content-Disposition header to force download with the original filename
            if 'Key' in obj:
                filename = obj['Key']
            else:
                filename = media_item.filename

            disposition = "attachment" if as_attachment else "inline"
            safe_filename = filename.replace('"', "").replace("\r", "").replace("\n", "")
            headers = {"Content-Disposition": f'{disposition}; filename="{safe_filename}"'}
            if private or allow_private:
                headers["Cache-Control"] = "private, no-store"
            streaming_rsp = StreamingResponse(obj['Body'].iter_chunks(), media_type=content_type, headers=headers)
            return streaming_rsp
        else:
            raise NotImplementedError("Media Item store not implemented")

    def upload_media_item(self, file, filename, description=None) -> models.MediaItem:
        file.file.seek(0)
        if settings.flocki_media_store == 'local':
            # The display filename never contributes to the filesystem path.
            # Exclusive creation also refuses an existing file or symlink.
            from src.app.tenancy.media import new_local_path

            file_path = new_local_path()
            with file_path.open("xb") as target:
                copyfileobj(file.file, target)

            media_item = CreateMediaItem(
                store=settings.flocki_media_store,
                address=str(file_path),
                created=datetime.now(),
                filename=filename,
                description=description,
                content_type=file.content_type)

        elif settings.flocki_media_store == 's3':
            from src.app.tenancy.media import s3_object_name

            object_name = s3_object_name(filename)
            if self.s3Utils.upload_file(file.file, object_name):
                media_item = CreateMediaItem(
                    store=settings.flocki_media_store,
                    address="s3://"+settings.flocki_s3_bucket_name+"/"+object_name,
                    created=datetime.now(),
                    filename=object_name,
                    description=description,
                    content_type=file.content_type
                )
            else:
                raise Exception("File upload failed")

        else:
            raise UnsupportedMediaItemStoreException("Unsupported media item store: " + settings.flocki_media_store)

        media_item_entity = self.media_factory.create_media_item_entity_from_media_item(media_item)
        media_item_entity = self.media_DAO.add_media_item(media_item_entity)
        return media_item_entity

    # create media item is intended to be called by the media routers as it returns the media item model, not the entity. Upload
    # media item returns the entity and is to be called by another service
    def create_media_item(self, file, filename, description=None):
        return self.media_factory.create_media_item_from_media_item_entity(self.upload_media_item(file, filename, description))

    def upload_image(self, file, filename, description):
        # TODO this is a bit of hack to make sure the extension is .jpg and not .jpeg
        FileUtils.use_jpg_content_type(file)
        return self.upload_media_item(file, filename, description)
