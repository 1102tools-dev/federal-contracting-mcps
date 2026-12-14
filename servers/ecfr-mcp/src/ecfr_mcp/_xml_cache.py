"""Bounded cache of public, dated eCFR XML, with miss coalescing.

Five minutes by default; the hosted service passes longer times per call.
"""
from collections import OrderedDict
import time
import xml.etree.ElementTree as ET
from ._pacing import _process_lock
from ._response_cache import monitor_call_active
from ._xml_text import _fix_entities


class XmlCache:
    def __init__(self, *, ttl=300, max_entries=128, max_bytes=32*1024*1024,
                 max_entry_bytes=2*1024*1024, clock=time.monotonic):
        self.ttl=ttl
        self.max_entries=max_entries
        self.max_bytes=max_bytes
        self.max_entry_bytes=max_entry_bytes
        self.clock=clock
        self.entries=OrderedDict()
        self.bytes=0
        self.hits=0
        self.misses=0
        self.monitor_hits=0
        self.monitor_misses=0

    def _get(self, key):
        now=self.clock()
        for expired in [k for k,(expiry,_,_) in self.entries.items() if expiry<=now]:
            self.bytes-=self.entries.pop(expired)[2]
        if key not in self.entries:
            return None
        self.entries.move_to_end(key)
        return self.entries[key][1]

    def stats(self):
        return {"hits": self.hits, "misses": self.misses, "entries": len(self.entries), "bytes": self.bytes,
                "monitor": {"hits": self.monitor_hits, "misses": self.monitor_misses}}

    def _count(self, hit):
        # 1102tools' own health checks are counted apart from real users.
        name=("monitor_" if monitor_call_active() else "")+("hits" if hit else "misses")
        setattr(self, name, getattr(self, name)+1)

    async def get_or_fetch(self, key, fetch, ttl=None):
        ttl=self.ttl if ttl is None else ttl
        found=self._get(key)
        if found is not None:
            self._count(True)
            return found
        # XML misses are already serialized upstream. One same-loop lock also
        # coalesces duplicate misses without an unbounded per-query lock map.
        async with _process_lock(f"ecfr-xml-cache:{id(self)}"):
            found=self._get(key)
            if found is not None:
                self._count(True)
                return found
            self._count(False)
            value=await fetch()  # Errors/cancellation never populate the cache.
            size=len(value.encode('utf-8'))
            if size>min(self.max_entry_bytes,self.max_bytes) or self.max_entries<1:
                return value
            try:
                ET.fromstring(_fix_entities(value))
            except ET.ParseError:
                return value
            while self.entries and (len(self.entries)>=self.max_entries or self.bytes+size>self.max_bytes):
                _,old=self.entries.popitem(last=False)
                self.bytes-=old[2]
            self.entries[key]=(self.clock()+ttl,value,size)
            self.bytes+=size
            return value
