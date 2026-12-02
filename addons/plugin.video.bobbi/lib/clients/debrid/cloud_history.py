"""Personal cloud rows contain a file reference. Resolve short URLs only on use."""
import hmac
import json
import re

from bobbi_core.account_scope import validate_snapshot
from bobbi_platform.runtime import call
from lib.api.debrid.base import ProviderException
from lib.clients.debrid.common import get_file_name, http_file_link, valid_file_id
from lib.utils.debrid.debrid_utils import FILE_CREDENTIAL_SETTINGS, get_debrid_helper
from lib.utils.general.utils import DebridType
from lib.utils.kodi.utils import get_setting


class CloudHistory:
    def __init__(self, provider):
        if provider not in (DebridType.RD, DebridType.TB, DebridType.OC):
            raise ValueError("UNKNOWN_CLOUD_HISTORY")
        self.provider = provider
        self.setting = FILE_CREDENTIAL_SETTINGS[provider]
        self.token = get_setting(self.setting, "")
        if not isinstance(self.token, str) or not self.token:
            raise ValueError("CLOUD_ACCOUNT_REQUIRED")
        self.account = validate_snapshot(call("account_status", {}))
        self.key = hmac.digest(self.token.encode(), json.dumps(self.account, sort_keys=True).encode(), "sha256")

    def current(self):
        return self.token == get_setting(self.setting, "") and self.account == call("account_status", {})

    def _sign(self, ref):
        return hmac.digest(self.key, json.dumps(ref, ensure_ascii=False, separators=(",", ":"),
                         sort_keys=True).encode(), "sha256").hex()

    def _scope(self):
        if not self.current():
            raise ValueError("CLOUD_ACCOUNT_CHANGED")
        helper = get_debrid_helper(self.provider)
        if self.token != helper.client.token or not self.current():
            raise ValueError("CLOUD_ACCOUNT_CHANGED")
        return helper

    def rows(self, page=1):
        if type(page) is not int or not 1 <= page <= 99999:
            raise ValueError("INVALID_HISTORY_PAGE")
        helper = self._scope()
        rows = []
        if self.provider == DebridType.RD:
            items = helper.client.get_user_downloads_list(page=page)
        else:
            items = helper.get_cloud_downloads()
        for row in items if isinstance(items, list) else ():
            if not isinstance(row, dict):
                continue
            if self.provider == DebridType.RD:
                parent, fid, name = "", row.get("id"), row.get("filename")
            elif self.provider == DebridType.TB:
                parent, fid, name = row.get("torrent_id"), row.get("file_id"), row.get("name")
            else:
                parent, fid, name = row.get("request_id"), "", row.get("name")
            if (not isinstance(name, str) or not name.strip()
                    or self.provider != DebridType.OC and not valid_file_id(fid)
                    or self.provider != DebridType.RD and not valid_file_id(parent)):
                continue
            ref = dict(provider=self.provider, page=page, parent=parent, file=fid, name=name)
            rows.append((str(row.get("updated_at") or row.get("created_at") or ""), dict(ref, proof=self._sign(ref))))
        if not self.current():
            raise ValueError("CLOUD_ACCOUNT_CHANGED")
        return [r for _, r in sorted(rows, key=lambda v:(v[0], v[1]["name"]), reverse=self.provider != DebridType.RD)]

    def resolve(self, row):
        if not isinstance(row, dict) or set(row) != {"provider","page","parent","file","name","proof"}:
            return None
        ref = dict(row)
        proof = ref.pop("proof")
        if (not isinstance(proof, str) or not re.fullmatch("[0-9a-f]{64}", proof)
                or ref["provider"] != self.provider or not hmac.compare_digest(self._sign(ref), proof)):
            return None
        helper = self._scope()
        if self.provider == DebridType.RD:
            items = helper.client.get_user_downloads_list(page=ref["page"])
            urls = [f.get("download") for f in items if isinstance(f, dict)
                    and f.get("id") == ref["file"] and f.get("filename") == ref["name"]]
        elif self.provider == DebridType.OC:
            files = helper.cloud_files(ref["parent"])
            urls = [f.get("url") for f in files if isinstance(f, dict) and get_file_name(f) == ref["name"]]
        else:
            files = [f for f in helper.get_cloud_downloads() if f.get("torrent_id") == ref["parent"]
                     and f.get("file_id") == ref["file"] and f.get("name") == ref["name"]]
            if len(files) != 1 or not self.current():
                return None
            data = helper.get_pack_link({"pack_info":{"torrent_id":ref["parent"],"file_id":ref["file"]}})
            urls = [(data or {}).get("url")]
        if len(urls) == 1 and http_file_link(urls[0]) and self.current():
            return urls[0]


def resolve_cloud_row(ref):
    if not isinstance(ref, dict):
        return None
    try:
        return CloudHistory(ref.get("provider")).resolve(ref)
    except (OSError, ValueError, RuntimeError, ProviderException):
        return None
