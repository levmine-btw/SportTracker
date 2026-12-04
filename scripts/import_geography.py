import csv
import io
import re
import zipfile
from pathlib import Path
from xml.etree import ElementTree

import time
import httpx

METADATA_URL = "https://fias.nalog.ru/WebServices/Public/GetLastDownloadFileInfo"
REGIONS = ("77", "50")
OUTPUT = Path(__file__).resolve().parents[1] / "config" / "geography-gar.csv"


class RemoteZip(io.RawIOBase):
    def __init__(self, client, url):
        self.client = client
        self.url = url
        self.position = 0
        self.size = None
        self._buffer_start = 0
        self._buffer = b""
        self._request_range(0, 0)
    
    def _get_range(self, start, end):
      for attempt in range(3):
          try:
              return self._request_range(start, end)
          except httpx.TransportError as error:
              if attempt == 2:
                  raise RuntimeError(
                      f"ФНС: не удалось скачать фрагмент {start}-{end} после трёх попыток"
                  ) from error
              print(f"ФНС: повтор запроса ({attempt + 2}/3)", flush=True)
              time.sleep(attempt + 1)

    def _request_range(self, start, end):
        if end - start + 1 > 32 * 1024 * 1024:
            raise ValueError("Requested ZIP range is too large")
        headers = {"Range": f"bytes={start}-{end}", "Accept-Encoding": "identity"}
        with self.client.stream("GET", self.url, headers=headers) as response:
            match = re.fullmatch(
                r"bytes (\d+)-(\d+)/(\d+)",
                response.headers.get("Content-Range", ""),
            )
            if response.status_code != 206 or not match:
                raise ValueError("The server did not return a ZIP byte range")
            first, last, total = map(int, match.groups())
            if (first, last) != (start, end) or self.size not in (None, total):
                raise ValueError("Unexpected ZIP byte range")
            self.size = total
            data = response.read()
            if len(data) != end - start + 1:
                raise ValueError("Incomplete ZIP byte range")
            return data

    def seekable(self):
        return True

    def tell(self):
        return self.position

    def seek(self, offset, whence=io.SEEK_SET):
        origin = (0, self.position, self.size)[whence]
        self.position = origin + offset
        return self.position

    def read(self, size=-1):
        start = self.position
        end = self.size if size < 0 else min(start + size, self.size)
        if end <= start:
            return b""

        window_size = 64 * 1024
        if end - start >= window_size:
            data = self._get_range(start, end - 1)
        else:
            buffer_end = self._buffer_start + len(self._buffer)
            if not (self._buffer_start <= start and end <= buffer_end):
                buffer_end = min(start + window_size, self.size)
                self._buffer = self._get_range(start, buffer_end - 1)
                self._buffer_start = start
            offset = start - self._buffer_start
            data = self._buffer[offset:offset + end - start]

        self.position = end
        return data


def settlements(archive, region):
    (member,) = [
        name for name in archive.namelist()
        if re.fullmatch(fr"{region}/AS_ADDR_OBJ_\d{{8}}_[^/]+\.XML", name)
    ]
    events = ElementTree.iterparse(io.BytesIO(archive.read(member)), events=("start", "end"))
    _, root = next(events)
    for event, element in events:
        if event != "end" or element.tag != "OBJECT":
            continue
        row = element.attrib
        if row["LEVEL"] in {"5", "6"} and row["ISACTUAL"] == row["ISACTIVE"] == "1":
            yield region, row["OBJECTID"], row["LEVEL"], row["TYPENAME"], row["NAME"]
        root.clear()


def main(output=OUTPUT):
    with httpx.Client(timeout=httpx.Timeout(20, connect=10), follow_redirects=True) as client:
        response = client.get(METADATA_URL)
        response.raise_for_status()
        release = response.json()
        with zipfile.ZipFile(RemoteZip(client, release["GarXMLFullURL"])) as archive:
            rows = {}
            for region in REGIONS:
                print(f"Читаю записи ГАР для региона {region}…", flush=True)
                rows[region] = list(settlements(archive, region))
    if not all(rows.values()):
        raise ValueError("The export is missing settlements for a region")

    temporary = output.with_suffix(".tmp")
    with temporary.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(("region_code", "object_id", "level", "type", "name"))
        for region, places in rows.items():
            writer.writerows(sorted(places, key=lambda row: (row[4].casefold(), row[1])))
            print(f"{region}: {len(places)}")
    temporary.replace(output)
    print(f"GAR {release['VersionId']}: {output}")


if __name__ == "__main__":
    main()