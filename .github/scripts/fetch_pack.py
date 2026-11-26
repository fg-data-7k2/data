"""Download one file over several ranged connections (the server sends each one slowly).

usage: python fetch_pack.py <url> <etag> <size> <out> [connections]
Every range carries If-Range with the ETag, so a pack replaced mid-download fails the copy
instead of mixing two packs. Each range resumes where it stopped, up to 8 tries."""
import sys
import threading
import time
from urllib.request import Request, urlopen


def fetch(url, etag, size, out, connections=6):
    step = -(-size // connections)
    ranges = [(start, min(start + step, size) - 1) for start in range(0, size, step)]
    with open(out, 'wb') as file:
        file.truncate(size)
    lock, failed = threading.Lock(), []

    def worker(first, last):
        at, tries = first, 0
        while at <= last:
            try:
                request = Request(url, headers={'Range': f'bytes={at}-{last}', 'If-Range': etag,
                                                'User-Agent': 'data-copy'})
                with urlopen(request, timeout=60) as response:
                    if response.status != 206 or response.headers.get('ETag', etag) != etag:
                        raise RuntimeError('The server replaced the pack during the copy')
                    with open(out, 'r+b') as file:
                        file.seek(at)
                        while at <= last and (chunk := response.read(min(1 << 20, last - at + 1))):
                            file.write(chunk)
                            at += len(chunk)
                if at <= last:
                    raise ConnectionError('the connection closed early')
            except RuntimeError as error:
                with lock:
                    failed.append(str(error))
                return
            except OSError as error:
                tries += 1
                if tries > 8:
                    with lock:
                        failed.append(f'bytes {at}-{last}: {error}')
                    return
                time.sleep(5 * tries)

    threads = [threading.Thread(target=worker, args=span) for span in ranges]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    if failed:
        raise SystemExit(failed[0])


if __name__ == '__main__':
    url, etag, size, out, *rest = sys.argv[1:]
    started = time.monotonic()
    fetch(url, etag, int(size), out, int(rest[0]) if rest else 6)
    seconds = time.monotonic() - started
    print(f'Copied {int(size) / 2**20:.0f} MB in {seconds / 60:.1f} min ({int(size) / 2**20 / seconds:.2f} MB/s)')
