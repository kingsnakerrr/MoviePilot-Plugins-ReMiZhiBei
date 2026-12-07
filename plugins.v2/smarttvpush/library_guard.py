"""Live provider-ID inventory. A failed request is never an empty library."""
import requests


class LibraryUnavailable(RuntimeError):
    pass


def emby_get(config, path, **params):
    host = str(config.get('host') or '').rstrip('/')
    key = config.get('apikey')
    if not host or not key:
        raise LibraryUnavailable('Emby 配置不完整')
    base = host if host.endswith('/emby') else host + '/emby'
    try:
        response = requests.get(base + '/' + path, params=params,
                                headers={'X-Emby-Token': key}, timeout=(10, 30))
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict) or not isinstance(data.get('Items'), list):
            raise ValueError('invalid items')
        return data
    except Exception as err:
        # No URLs or tokens in plugin/TG logs.
        raise LibraryUnavailable('Emby 核验失败：' + type(err).__name__) from None


def inventory(configs, tmdb_id, title='', year=''):
    if not configs:
        raise LibraryUnavailable('没有已启用的 Emby，已阻止下载')
    merged = {}
    for config in configs:
        data = emby_get(config, 'Items', Recursive='true', IncludeItemTypes='Series',
                        AnyProviderIdEquals='tmdb.' + str(tmdb_id), Fields='ProviderIds', Limit=100)
        if int(data.get('TotalRecordCount', len(data['Items']))) > len(data['Items']):
            raise LibraryUnavailable('Emby 匹配结果过多，需人工核对')
        matches = [x for x in data['Items'] if str((x.get('ProviderIds') or {}).get('Tmdb')) == str(tmdb_id)]
        if data['Items'] and not matches:
            raise LibraryUnavailable('Emby 未按 TMDB ID 返回结果，停止下载')
        if not matches and title:
            names = emby_get(config, 'Items', Recursive='true', IncludeItemTypes='Series',
                             SearchTerm=title, Fields='ProviderIds', Limit=50)['Items']
            for item in names:
                if item.get('Name') == title and (not item.get('ProductionYear') or not year or str(item['ProductionYear']) == str(year)):
                    raise LibraryUnavailable('库内存在同名剧但 TMDB ID 不一致或缺失，需先修正识别')
        for show in matches:
            data = emby_get(config, 'Shows/' + str(show['Id']) + '/Episodes', IsMissing='false', Fields='Path')
            if int(data.get('TotalRecordCount', len(data['Items']))) > len(data['Items']):
                raise LibraryUnavailable('Emby 集数返回不完整，停止下载')
            for episode in data['Items']:
                if episode.get('IsMissing') or episode.get('LocationType') == 'Virtual':
                    continue
                season, first = episode.get('ParentIndexNumber'), episode.get('IndexNumber')
                if season is None or first is None:
                    raise LibraryUnavailable('库内剧集缺少季集编号，需先修正识别')
                last = int(episode.get('IndexNumberEnd') or first)
                if not 0 < int(first) <= last <= 10000:
                    raise LibraryUnavailable('库内集号异常，停止下载')
                merged.setdefault(int(season), set()).update(range(int(first), last + 1))
    return merged
