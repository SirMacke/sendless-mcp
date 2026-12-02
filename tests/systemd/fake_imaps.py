"""A minimal IMAPS server for the systemd end-to-end check in CI.

It answers just the commands that list_inbox sends, over TLS with a
certificate from a throwaway CA that CI adds to the system trust store.
Usage: fake_imaps.py CERT KEY PASSWORD [PORT]
"""

import socket
import ssl
import sys

HEADER = b"From: sender@example.com\r\nSubject: Hello from CI\r\n\r\n"


def serve(connection, password):
    stream = connection.makefile("rwb")

    def send(*lines):
        stream.write(b"".join(line + b"\r\n" for line in lines))
        stream.flush()

    send(b"* OK [CAPABILITY IMAP4rev1 UIDPLUS] fake ready")
    while line := stream.readline():
        tag, _, rest = line.rstrip(b"\r\n").partition(b" ")
        command = rest.split(b" ", 1)[0].upper()
        if command == b"CAPABILITY":
            send(b"* CAPABILITY IMAP4rev1 UIDPLUS", tag + b" OK done")
        elif command == b"LOGIN":
            ok = rest.endswith(b'"' + password + b'"') or rest.endswith(b" " + password)
            send(tag + (b" OK logged in" if ok else b" NO [AUTHENTICATIONFAILED] wrong password"))
        elif command in (b"EXAMINE", b"SELECT"):
            send(b"* 1 EXISTS", b"* OK [UIDVALIDITY 42] ok", tag + b" OK [READ-ONLY] done")
        elif command == b"UID" and b" SEARCH " in rest.upper():
            send(b"* SEARCH 7", tag + b" OK done")
        elif command == b"UID" and b" FETCH " in rest.upper():
            stream.write(b"* 1 FETCH (UID 7 BODY[HEADER.FIELDS (FROM SUBJECT)] {%d}\r\n" % len(HEADER)
                         + HEADER + b")\r\n" + tag + b" OK done\r\n")
            stream.flush()
        elif command == b"LOGOUT":
            send(b"* BYE", tag + b" OK done")
            break
        else:
            send(tag + b" BAD unsupported")


def main():
    cert, key, password = sys.argv[1:4]
    port = int(sys.argv[4]) if len(sys.argv) > 4 else 9993
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    with socket.create_server(("127.0.0.1", port)) as listener:
        print(f"fake IMAPS on 127.0.0.1:{port}", flush=True)
        while True:
            raw, _ = listener.accept()
            try:
                with context.wrap_socket(raw, server_side=True) as connection:
                    serve(connection, password.encode("ascii"))
            except (OSError, ssl.SSLError) as error:
                print(f"connection failed: {error}", flush=True)


if __name__ == "__main__":
    main()
