
import os
import time
import fcntl
import hashlib


def should_process_image(phone_number):
    cache_dir = "/tmp/whatsapp_image_cache"
    os.makedirs(cache_dir, exist_ok=True)

    filename = hashlib.sha256(
        phone_number.encode()
    ).hexdigest()

    filepath = os.path.join(cache_dir, filename)

    fd = os.open(filepath, os.O_CREAT | os.O_RDWR, 0o666)

    with os.fdopen(fd, "r+") as f:
        # Lock shared across Gunicorn workers
        fcntl.flock(f, fcntl.LOCK_EX)

        try:
            f.seek(0)
            last_time = f.read().strip()

            current_time = time.time()

            if last_time:
                difference = current_time - float(last_time)

                if difference < 4:
                    return False

            f.seek(0)
            f.truncate()
            f.write(str(current_time))
            f.flush()

            return True

        finally:
            fcntl.flock(f, fcntl.LOCK_UN)