from .common import media, read, record, text_file


def load(args, client):
    files = []
    if args.transcript:
        files.append(text_file(read(args.transcript).decode("utf-8-sig")))
    if args.file:
        files.append(media(read(args.file), "recording" + args.file.suffix.lower()))
    yield record(args.id, args.title, args.recorded_at, files)
