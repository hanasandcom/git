"""Run under the deployment user with flock. Never infer account links by name."""
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
from urllib.error import HTTPError
from urllib.request import Request, build_opener, HTTPRedirectHandler
from urllib.parse import quote

ROOT = Path.home() / '.config/hanasand-git'
API = 'http://127.0.0.1:3900/api/v1'
HANDLE = re.compile(r'[a-zA-Z0-9][a-zA-Z0-9._-]{0,99}')
os.umask(0o077)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def sql(value):
    return "convert_from(decode('%s','hex'),'UTF8')" % value.encode().hex()


def db(statement, database='hanasand_identity_database'):
    out = subprocess.run(['docker','exec','-i',database,'sh','-c',
        'psql -XqAt -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"'],
        input=statement, text=True, capture_output=True, check=True)
    return [json.loads(line) for line in out.stdout.splitlines()]


def rows(statement):
    return db('select row_to_json(t) from ('+statement+') t')


def issue(path, login, scopes):
    if not path.exists():
        result = subprocess.run(['docker','exec','-u','git','git_ui','forgejo','admin','user',
            'generate-access-token','--username',login,'--token-name','hanasand-'+path.parent.name+'-'+secrets.token_hex(5),
            '--scopes',scopes,'--raw'],capture_output=True,text=True,check=True)
        token = result.stdout.strip()
        if not re.fullmatch('[a-f0-9]{40,128}', token):
            raise ValueError('Unexpected token format')
        with path.open('x') as dest:
            dest.write(token)
    return path.read_text().strip()


def request(url, token=None, method='GET', data=None):
    headers = {'User-Agent':'Hanasand-Forgejo-Sync', 'Content-Type':'application/json'}
    if token:
        headers['Authorization']='token '+token
    req = Request(url, headers=headers,method=method,data=json.dumps(data).encode() if data is not None else None)
    with build_opener(NoRedirect).open(req,timeout=120) as response:
        return json.loads(response.read() or b'null')


def api(path, method='GET', data=None):
    return request(API+path,(ROOT/'sync').read_text().strip(),method,data)


def bootstrap():
    if db("""select json_build_array(id,name,type,is_admin) from "user" where id in (1,2004) order by id""",'git_db') != [
            [1,'eirikhanasand',0,True],[2004,'hanasandcom',1,False]]:
        raise ValueError('Unexpected initial accounts')
    db("""BEGIN;
    INSERT INTO forgejo_users(user_id,forgejo_id,login)
    SELECT id,1,username FROM users WHERE id='eirikhanasand' AND username=id AND active ON CONFLICT DO NOTHING;
    INSERT INTO forgejo_organizations(organization_id,forgejo_id,login)
    SELECT id,2004,'hanasandcom' FROM organizations WHERE id='3e735e7b-4d7f-444d-9806-231fa26cfcec'
      AND slug='hanasand' AND status='active' ON CONFLICT DO NOTHING;
    INSERT INTO user_roles(user_id,role_id) SELECT user_id,'git' FROM forgejo_users
    WHERE user_id='eirikhanasand' AND forgejo_id=1 ON CONFLICT DO NOTHING;
    COMMIT;""")
    issue(ROOT/'sync','eirikhanasand','write:admin,write:organization,read:user')


def sync_user(u):
    login = u['login'] or u['username']
    if not HANDLE.fullmatch(login):
        raise ValueError('Invalid login')
    uid = u['forgejo_id']
    if not uid:
        created=api('/admin/users','POST',dict(username=login,email=secrets.token_hex(16)+'@users.hanasand.invalid',
            password=secrets.token_urlsafe(40)+'!aB2',must_change_password=False,send_notify=False,visibility='private'))
        uid=int(created['id'])
        db(f"INSERT INTO forgejo_users(user_id,forgejo_id,login) VALUES({sql(u['id'])},{uid},{sql(login)})")
    info=api('/users/'+login)
    if info['id'] != uid:
        raise ValueError('Account binding changed')
    enabled=bool(u['allowed'] and login==u['username'])
    if enabled != u['enabled'] or not u['forgejo_id']:
        if uid != 1:
            api('/admin/users/'+login,'PATCH',dict(login_name=login,source_id=0,active=True,prohibit_login=not enabled))
        db(f'UPDATE forgejo_users SET enabled={str(enabled)} WHERE forgejo_id={uid}')
    reader=ROOT/'readers'/str(uid)
    if enabled:
        issue(reader,login,'read:repository,read:user,read:organization')
    else:
        reader.unlink(missing_ok=True)
    return login


def sync_org(org, people):
    slug=org['login'] or org['slug']
    if not HANDLE.fullmatch(slug):
        raise ValueError('Invalid organization')
    members=rows("SELECT user_id,role FROM organization_members WHERE status='active' AND organization_id="+sql(org['id'])) if org['active'] else []
    desired={'Owners':set(),'Hanasand content':set(),'Hanasand members':set()}
    for member in members:
        name=people.get(member['user_id'])
        if name:
            role=member['role']
            team='Owners' if role in ('owner','admin') else 'Hanasand content' if role=='content' else 'Hanasand members'
            desired[team].add(name)
    if not org['login']:
        if not desired['Owners']:
            return
        owner=sorted(desired['Owners'])[0]
        obj=api('/admin/users/'+owner+'/orgs','POST',dict(username=slug,visibility='private'))
        db(f"INSERT INTO forgejo_organizations VALUES({sql(org['id'])},{int(obj['id'])},{sql(slug)})")
    elif api('/orgs/'+slug)['id']!=org['forgejo_id']:
        raise ValueError('Organization binding changed')
    route='/orgs/'+slug+'/teams'
    teams={team['name']:team for team in api(route+'?limit=50')}
    for name,wanted in desired.items():
        if name not in teams and wanted and name!='Owners':
            teams[name]=api(route,'POST',dict(name=name,permission='write' if name.endswith('content') else 'read',
                includes_all_repositories=False,units=['repo.code']))
        if name not in teams:
            continue
        path='/teams/'+str(teams[name]['id'])+'/members'
        current=set()
        page=1
        while True:
            batch=api(path+'?limit=50&page='+str(page))
            current.update(item['login'] for item in batch)
            if len(batch)<50:
                break
            page+=1
        for login in wanted-current:
            api(path+'/'+login,'PUT')
        for login in (current-wanted) & set(people.values()):
            if name=='Owners' and not wanted:
                continue
            api(path+'/'+quote(login,safe=''),'DELETE')


def reconcile():
    people={}
    for u in rows("""SELECT u.id,u.username,f.login,f.forgejo_id,f.enabled,
        u.active AND u.account_type='user' AND u.deletion_scheduled_at IS NULL AND r.role_id IS NOT NULL AS allowed,
        u.active AND u.account_type='user' AND u.deletion_scheduled_at IS NULL AS valid
        FROM users u FULL JOIN forgejo_users f ON f.user_id=u.id
        LEFT JOIN user_roles r ON r.user_id=u.id AND r.role_id='git'
        WHERE f.login IS NOT NULL OR (u.active AND u.account_type='user' AND u.id!='anonymous' AND u.deletion_scheduled_at IS NULL)"""):
        try:
            login=sync_user(u)
            if u['valid']:
                people[u['id']]=login
        except Exception as exc:
            print('User sync error',u['id'],type(exc).__name__,getattr(exc,'code',''),flush=True)
            raise
    for org in rows("""SELECT o.id,o.slug,f.login,f.forgejo_id,o.status='active' AS active FROM organizations o
        FULL JOIN forgejo_organizations f ON f.organization_id=o.id WHERE f.login IS NOT NULL OR o.status='active'"""):
        sync_org(org,people)


if __name__=='__main__':
    if '--bootstrap' in sys.argv:
        bootstrap()
    reconcile()
