import contextlib
import fcntl
import os
import secrets
import stat
import yaml


def args_to_config_path(*args, root: callable) -> str:
    ''' formats args so code isn't duplicated in every repository '''
    if not args:
        args = ['config.yaml']
    elif args[-1].endswith('.yaml') or args[-1].endswith('.yml'):
        args = list(args)
    elif len(args) == 1:
        args = [f'{args[0]}.yaml']
    else:
        variables = [arg for arg in args[:-1]]
        variables.append(f'{args[-1]}.yaml')
        args = variables
    args.insert(0, 'config')
    return root(*args)


@contextlib.contextmanager
def _locked(path):
    ''' one reader and writer of the file at a time, between threads and between
    processes (the CLI is one). The lock is a file beside it, opened anew each
    time, as flock holds per open file. '''
    # read only is enough to lock, so whoever made the file does not matter
    fd = os.open(f'{os.path.realpath(path)}.lock', os.O_RDONLY | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


@contextlib.contextmanager
def _replacing(path):
    ''' a file to write that takes the place of the one at path only once it is
    whole on the disk: a reader, or a stop midway, never meets half a file.
    The mode and, where allowed, the owner stay; a link stays a link. '''
    target = os.path.realpath(path)
    try:
        before = os.stat(target)
    except FileNotFoundError:
        before = None
    temp = f'{target}.{secrets.token_hex(8)}.tmp'
    # a new file gets the mode open() would give it; one that replaces another
    # is private until it has that one's mode
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666 if before is None else 0o600)
    try:
        with os.fdopen(fd, 'w') as f:
            if before is not None:
                with contextlib.suppress(OSError):  # only root may give a file away
                    os.fchown(f.fileno(), before.st_uid, before.st_gid)
                os.fchmod(f.fileno(), stat.S_IMODE(before.st_mode))
            yield f
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp, target)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temp)
        raise


def read(*args, path: str = None, root: callable = None):
    ''' gets configuration out of the yaml file '''
    path = path or args_to_config_path(*args, root=root)
    if os.path.exists(path):
        with open(path, mode='r') as f:
            return f.readlines()
    return []


def write(
    *args,
    lines: list,
    path: str = None,
    root: callable = None,
):
    ''' writes lines to the file at path '''
    path = path or args_to_config_path(*args, root=root)
    with _replacing(path) as f:
        f.writelines(lines)


def get(*args, path: str = None, root: callable = None, decrypt: callable = None):
    ''' gets configuration out of the yaml file '''
    path = path or args_to_config_path(*args, root=root)
    if os.path.exists(path):
        with open(path, mode='r') as f:
            try:
                return yaml.load(f, Loader=yaml.FullLoader) or {}
            except AttributeError:
                return yaml.load(f) or {}
    return {}


def put(
    *args,
    data: dict = None,
    path: str = None,
    root: callable = None,
) -> dict:
    ''' makes a yaml fill somewhere in config folder '''
    if data is not None:
        path = path or args_to_config_path(*args, root=root)
        with _replacing(path) as f:
            yaml.dump(data, f, default_flow_style=False)
    return path


def add(
    *args,
    data: dict = None,
    path: str = None,
    root: callable = None,
) -> dict:
    ''' makes a yaml fill somewhere in config folder '''
    if data is not None:
        path = path or args_to_config_path(*args, root=root)
        with _locked(path):
            existing = get(path=path)
            put(data={**existing, **data}, path=path)
    return path


def remove(*keys, path: str = None, root: callable = None) -> dict:
    ''' takes keys out of the config file; returns the ones that were there, with their values '''
    path = path or args_to_config_path(root=root)
    with _locked(path):
        existing = get(path=path)
        removed = {key: existing.pop(key) for key in keys if key in existing}
        if removed:
            put(data=existing, path=path)
    return removed


def root(path: str = '', *args):
    ''' produces a path string of project path plus args '''
    return os.path.abspath(
        os.path.join(os.path.dirname(os.path.dirname(path)), *args))


def env(root: callable = None, get: callable = None):
    return os.environ.get(
        f'{os.path.basename(root()).upper()}_ENV', get().get('env', None))


def var(name: str, set: str = None, default: str = None) -> str:
    if set:
        os.environ[name] = set
        return set
    if default and os.environ.get(name, None) is None:
        os.environ[name] = default
        return default
    return os.environ.get(name, None)
