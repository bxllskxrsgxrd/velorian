"""Server-selected directory, exact owned names and no-follow descriptor operations."""
import os
import re
import stat
from contextlib import contextmanager

MAX_DIRECTORY_ENTRIES=4096


@contextmanager
def directory(path,*,create=False):
    if create:path.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
    descriptor=os.open(path.parent,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
    try:
        metadata=os.fstat(descriptor)
        if metadata.st_uid!=os.getuid() or metadata.st_mode & 0o022:raise OSError('unsafe_log_directory')
        yield descriptor
    finally:os.close(descriptor)


def owned_kind(base,name):
    if name==base:return 'active'
    if name==base+'.compress.tmp':return 'temporary'
    pattern=re.escape(base)+r'\.(?:[1-9][0-9]{0,2}|r-[0-9]{20}-[0-9a-f]{32})(\.gz)?'
    if re.fullmatch(pattern,name):return 'gzip' if name.endswith('.gz') else 'archive'
    return None


def regular(metadata):
    return stat.S_ISREG(metadata.st_mode) and metadata.st_nlink==1 and metadata.st_uid==os.getuid()


def inventory(descriptor,base):
    found=[];complete=True
    with os.scandir(descriptor) as entries:
        for index,entry in enumerate(entries):
            if index>=MAX_DIRECTORY_ENTRIES:complete=False;break
            kind=owned_kind(base,entry.name)
            if kind is None:continue
            try:metadata=entry.stat(follow_symlinks=False)
            except FileNotFoundError:complete=False;continue
            if not regular(metadata):complete=False;continue
            found.append((entry.name,kind,metadata))
    return found,complete


def open_regular(descriptor,name,flags=os.O_RDONLY):
    result=os.open(name,flags|os.O_NOFOLLOW|os.O_NONBLOCK,0o600,dir_fd=descriptor)
    try:
        if not regular(os.fstat(result)):raise OSError('unsafe_log_file')
        return result
    except BaseException:
        os.close(result);raise


def unlink_regular(descriptor,name,metadata):
    current=os.stat(name,dir_fd=descriptor,follow_symlinks=False)
    if not regular(current) or (current.st_dev,current.st_ino)!=(metadata.st_dev,metadata.st_ino):raise OSError('changed_log_file')
    os.unlink(name,dir_fd=descriptor)
