import os
from uuid import uuid4
from mimetypes import guess_extension

from starlette.datastructures import Headers

class FileUtils:
    @staticmethod
    def new_upload_name(file):
        extension = FileUtils.get_file_extension(file)
        stem = uuid4().hex
        if extension.isascii() and extension.isalnum() and len(extension) <= 12:
            return f"{stem}.{extension.lower()}"
        return stem

    @staticmethod
    def use_jpg_content_type(file):
        # UploadFile.content_type is read-only. Replacing the header keeps the
        # previous assignment of image/jpg, which is what gets stored and used
        # when guessing the file extension.
        if file.content_type == 'image/jpeg':
            headers = dict(file.headers.items())
            headers['content-type'] = 'image/jpg'
            file.headers = Headers(headers)

    @staticmethod
    def get_file_extension(file):
        extension = guess_extension(file.content_type or "")
        if extension is None:
            # get file extension from filename
            extension = os.path.splitext(file.filename or "")[1]
            if extension is None:
                raise Exception("no file extension found")
        #remove leading dot if starts with dot
        if extension.startswith('.'):
            extension = extension[1:]
        return extension
