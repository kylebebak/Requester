import os
import tempfile
from typing import cast

import sublime
import sublime_plugin

from ..core import RequestCommandMixin
from ..core.helpers import absolute_path, get_transfer_indicator, truncate
from ..core.responses import Response
from ..deps import requests
from .request import RequestsMixin


class Download(RequestsMixin, RequestCommandMixin):
    """Download a file to disk."""

    CANCELLED = False

    def __init__(self, req, filename, overwrite=False):
        Download.CANCELLED = False
        self.config = sublime.load_settings("Requester.sublime-settings")
        self.view = cast("sublime.View", sublime.active_window().active_view())
        self.run_initial_request(req, filename, overwrite)

    def run_initial_request(self, req, filename, overwrite=False):
        requests_method = getattr(requests, req.method.lower())
        try:
            res = requests_method(*req.args, stream=True, **req.kwargs)
        except Exception as e:
            sublime.error_message("Download Error: {}".format(e))
            return

        response = Response(req, res, None)
        self.handle_response(response)
        self.handle_responses([response])
        self.persist_requests([response])  # persist initial request before starting download

        if res.status_code != 200:
            sublime.error_message(
                "Download Error: response status code is not 200\n\n{}".format(truncate(res.text, 500))
            )
            if sublime.load_settings("Requester.sublime-settings").get("only_download_for_200", True):
                return
        # Never replace an existing file with a non-200 response, even when overwrite is requested
        self.download_file(res, filename, overwrite and res.status_code == 200)

    def download_file(self, res, filename, overwrite=False):
        filename = absolute_path(os.path.expanduser(filename), self.view)  # attempts to resolve '~'
        if filename is None:
            sublime.error_message("Download Error: requester file must be saved to use relative path")
            return

        # show download indicator in newly opened response tab
        view = cast("sublime.View", sublime.active_window().active_view())
        length = int(res.headers.get("content-length") or 0)
        chunk_size = cast("int", sublime.load_settings("Requester.sublime-settings").get("chunk_size", 1024))
        chunk_size = max(int(chunk_size), 128)
        basename = os.path.basename(filename)

        def download(filename, replace=False):
            chunk_count = 0
            temporary = None

            def write(f):
                nonlocal chunk_count
                for chunk in res.iter_content(chunk_size):
                    if self.CANCELLED:
                        break
                    f.write(chunk)
                    chunk_count += 1
                    view.set_status(
                        "requester.download",
                        "Requester Download: {}".format(
                            get_transfer_indicator(basename, chunk_count * chunk_size, length)
                        ),
                    )

            try:
                if replace:  # write to a sibling temp file, then replace the target atomically
                    fd, temporary = tempfile.mkstemp(
                        dir=os.path.dirname(os.path.abspath(filename)),
                        prefix=os.path.basename(filename) + ".",
                        suffix=".tmp",
                    )
                    with os.fdopen(fd, "wb") as f:
                        write(f)
                else:
                    with open(filename, "xb") as f:  # don't overwrite file if it already exists
                        write(f)
                if self.CANCELLED:
                    view.set_status("requester.download", "Requester Download Cancelled: {}".format(filename))
                    os.remove(temporary or filename)
                    return
                if temporary:
                    os.replace(temporary, filename)  # only replace after a complete download
                view.set_status("requester.download", "Requester Download Completed: {}".format(filename))
            except Exception:
                if temporary:
                    try:
                        os.remove(temporary)
                    except OSError:
                        pass
                raise

        if not basename or os.path.isdir(filename):
            count, suffix = 1, ""
            filename = os.path.join(filename, res.url.split("/")[-1])
            file, extension = os.path.splitext(filename)
            extension = extension.split("?")[0]
            while True:
                target = file + suffix + extension
                replace = overwrite and suffix == ""
                if replace and os.path.isdir(target):  # can't replace a directory, use the suffix fallback
                    count, suffix = count + 1, "-{}".format(count)
                    continue
                try:
                    download(target, replace)
                    break
                except FileExistsError:  # retry download if filename exists
                    count, suffix = count + 1, "-{}".format(count)
                except Exception as e:
                    sublime.error_message("Download Error: {}".format(e))
                    break
        else:
            try:
                download(filename, overwrite)
            except Exception as e:
                sublime.error_message("Download Error: {}".format(e))


class RequesterCancelDownloadsCommand(sublime_plugin.ApplicationCommand):
    """Cancel all outstanding downloads."""

    def run(self):
        Download.CANCELLED = True
