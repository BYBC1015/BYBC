"""Equivalent Windows path forms must not reject safe concurrent uploads."""
from pathlib import Path, PureWindowsPath, PurePosixPath
import os

import pytest
from test_library_uploads import library, physical, upload


@pytest.mark.skipif(os.name!='nt', reason='Windows extended path representation')
def test_upload_retry_download_and_cleanup_accept_extended_resolved_path(client,repo,settings,library,monkeypatch):
    project,csrf=library
    original=Path.resolve
    def extended(self,*args,**kwargs):
        resolved=original(self,*args,**kwargs)
        if self.suffix=='.txt' and not str(resolved).startswith('\\\\?\\'):
            return Path('\\\\?\\'+str(resolved))
        return resolved
    monkeypatch.setattr(Path,'resolve',extended)
    first=upload(client,csrf)
    assert first.status_code==201,first.text
    repeat=upload(client,csrf)
    assert repeat.status_code==201,repeat.text
    assert repeat.json()['attachment']['id']==first.json()['attachment']['id']
    assert client.get(first.json()['attachment']['download_url']).content==b'real file'
    assert len(physical(settings))==len(repo.list_attachments(project['id']))==1


@pytest.mark.skipif(os.name!='nt', reason='Windows extended path representation')
def test_extended_path_cannot_turn_outside_directory_into_safe_upload(client,repo,settings,library,monkeypatch,tmp_path):
    project,csrf=library
    original=Path.resolve
    outside=original(tmp_path/'outside')
    def escaped(self,*args,**kwargs):
        if self.suffix=='.txt':return Path('\\\\?\\'+str(outside/self.name))
        return original(self,*args,**kwargs)
    monkeypatch.setattr(Path,'resolve',escaped)
    response=upload(client,csrf)
    assert response.status_code==400
    assert not physical(settings) and not repo.list_attachments(project['id']) and not outside.exists()


@pytest.mark.parametrize('child,parent,expected',[
    (r'\\?\T:\files\project\a.txt',r'T:\files',True),
    (r'T:\files\project\a.txt',r'\\?\T:\files',True),
    (r'\\?\UNC\server\share\files\a.txt',r'\\server\share\files',True),
    (r'\\?\T:\files-other\a.txt',r'T:\files',False),
    (r'\\?\S:\files\a.txt',r'T:\files',False),
    (r'\\?\T:\files\..\a.txt',r'T:\files',False),
    (r'\\?\T:\files',r'T:\files',False),
])
def test_windows_resolved_path_containment_remains_strict(child,parent,expected):
    from codex_hub.filesystem_paths import resolved_path_within
    assert resolved_path_within(PureWindowsPath(child),PureWindowsPath(parent)) is expected


def test_posix_paths_keep_literal_windows_looking_names_and_strict_boundaries():
    from codex_hub.filesystem_paths import resolved_path_within
    assert resolved_path_within(PurePosixPath('/files/a.txt'),PurePosixPath('/files'))
    assert not resolved_path_within(PurePosixPath('/files-other/a.txt'),PurePosixPath('/files'))
    assert not resolved_path_within(PurePosixPath('/files/../a.txt'),PurePosixPath('/files'))
