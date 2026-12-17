"""Smite 1 startup survives a Hi-Rez outage when gods and items are cached."""
import asyncio
import json
import sys
from types import SimpleNamespace

import pytest

from SmiteProvider import SmiteProvider

module = sys.modules['SmiteProvider']


class Catalogue:
    @staticmethod
    def from_json(row):
        return SimpleNamespace(id=row['id'])


@pytest.fixture
def provider(tmp_path, monkeypatch):
    for attr, name in (('GODS_FILE', 'gods.json'), ('ITEMS_FILE', 'items.json'),
                       ('SMITE_PATCH_VERSION_FILE', 'version')):
        monkeypatch.setattr(SmiteProvider, attr, str(tmp_path / name))
    monkeypatch.setattr(SmiteProvider, '_SmiteProvider__config',
                        {'hirezDevId': 'dev', 'hirezAuthKey': 'key'})
    monkeypatch.setattr(module, 'God', Catalogue)
    monkeypatch.setattr(module, 'Item', Catalogue)
    return SmiteProvider(silent=True)


def outage(error):
    async def get_patch_info(self):
        raise error
    return get_patch_info


@pytest.mark.parametrize('error', [ConnectionError('Failed to connect'), asyncio.TimeoutError()])
async def test_outage_serves_cached_catalogue(provider, tmp_path, monkeypatch, error):
    (tmp_path / 'gods.json').write_text(json.dumps([{'id': 1}]))
    (tmp_path / 'items.json').write_text(json.dumps([{'id': 2}]))
    (tmp_path / 'version').write_text('11.5')
    monkeypatch.setattr(SmiteProvider, 'get_patch_info', outage(error))

    async def refresh(self):
        raise AssertionError('must not refresh during an outage')
    monkeypatch.setattr(SmiteProvider, 'get_gods', refresh)
    monkeypatch.setattr(SmiteProvider, 'get_items', refresh)

    await provider.create()

    assert set(provider.gods) == {1}
    assert set(provider.items) == {2}
    assert (tmp_path / 'version').read_text() == '11.5'


async def test_outage_without_cache_still_fails(provider, monkeypatch):
    monkeypatch.setattr(SmiteProvider, 'get_patch_info', outage(ConnectionError('Failed to connect')))
    with pytest.raises(ConnectionError):
        await provider.create()
