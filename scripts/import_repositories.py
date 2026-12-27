"""Import public GitHub and GitLab profiles. No credentials or URLs from chat."""
from identity_sync import API, HANDLE, ROOT, HTTPError, db, issue, request, rows, sql
from urllib.parse import quote


def catalog(host, profile):
    if not HANDLE.fullmatch(profile) or host not in ('github.com','gitlab.com'):
        raise ValueError('Invalid source')
    github = host=='github.com'
    if github:
        endpoint='https://api.github.com/users/'+profile+'/repos?type=owner&sort=full_name'
    else:
        users=request('https://gitlab.com/api/v4/users?username='+profile)
        user,=[u for u in users if u['username'].lower()==profile.lower()]
        endpoint='https://gitlab.com/api/v4/users/'+str(int(user['id']))+'/projects?visibility=public&order_by=id'
    page=1
    found={}
    while True:
        batch=request(endpoint+'&per_page=100&page='+str(page))
        for item in batch:
            owner, name=item['full_name' if github else 'path_with_namespace'].split('/',1)
            if owner.lower()!=profile.lower() or not HANDLE.fullmatch(name):
                raise ValueError('Unexpected repository path')
            found[item['id']]=(name,'https://'+host+'/'+owner+'/'+name+'.git')
        if len(batch)<100:
            return list(found.values())
        page+=1


def imports(job):
    uid=int(job['forgejo_id'])
    login=job['login']
    source=catalog(job['provider'],job['profile'])
    if not source:
        return 'No public repositories found.'
    directory=ROOT/'imports'
    directory.mkdir(exist_ok=True)
    writer=issue(directory/str(uid),login,'write:repository,read:user')
    if request(API+'/user',writer)['id']!=uid:
        raise ValueError('Unexpected account')
    imported=skipped=failed=0
    for name,clone in source:
        if not db(f"""SELECT 1 FROM forgejo_users f JOIN user_roles r USING(user_id)
            JOIN users u ON u.id=f.user_id WHERE f.forgejo_id={uid} AND f.enabled AND r.role_id='git'
            AND u.active AND u.username=f.login AND u.deletion_scheduled_at IS NULL"""):
            return 'Import stopped because Git access changed.'
        try:
            try:
                request(API+'/repos/'+quote(login,safe='')+'/'+name,writer)
                skipped+=1
                continue
            except HTTPError as exc:
                if exc.code!=404:
                    raise
            request(API+'/repos/migrate',writer,'POST',dict(service='git',clone_addr=clone,
                repo_name=name,repo_owner=login,private=True,mirror=False,issues=False,wiki=False))
            imported+=1
        except (OSError,ValueError):
            failed+=1
    return f'Last import: {imported} imported, {skipped} already present, {failed} failed.'


if __name__=='__main__':
    for job in rows("""SELECT i.*,f.forgejo_id,f.login FROM forgejo_imports i
        JOIN forgejo_users f USING(user_id) JOIN user_roles r USING(user_id)
        WHERE i.finished_at IS NULL AND f.enabled AND r.role_id='git' ORDER BY requested_at"""):
        try:
            summary=imports(job)
        except Exception as error:
            print('Import error',type(error).__name__,getattr(error,'code',''),flush=True)
            summary='Import failed. Check the public profile URL and retry.'
        db(f"""UPDATE forgejo_imports SET finished_at=now(),summary={sql(summary)}
            WHERE user_id={sql(job['user_id'])} AND finished_at IS NULL""")
