import time
from email.utils import parsedate_to_datetime
from typing import Dict, List, Optional, Tuple

import httpx
from loguru import logger
from config import MONITOR_SORSA_KEY, TWITTERAPI_KEY
from db.database import record_api_call

_HEADERS = {"X-API-Key": TWITTERAPI_KEY}
BASE_URL = "https://api.twitterapi.io"


def _monitor_tweet(row: Dict) -> Dict:
    """Map a Sorsa result to the fields used by the keyword filters and SQLite."""
    user = row["user"] if isinstance(row.get("user"), dict) else {}
    joined = user.get("created_at") or ""
    if joined:
        try:
            joined = parsedate_to_datetime(joined).date().isoformat()
        except (ValueError, TypeError, OverflowError):
            joined = ""
    media = []
    for item in row.get("entities") or []:
        if not isinstance(item, dict) or item.get("type") not in ("photo", "video", "animated_gif"):
            continue
        url = item.get("preview") or (item.get("link") if item["type"] == "photo" else None)
        if url:
            media.append({"type": item["type"], "media_url_https": url})
    return {
        "id": row["id"], "text": row.get("full_text") or "",
        "url": f"https://x.com/i/status/{row['id']}", "createdAt": row.get("created_at"),
        "likeCount": row.get("likes_count"), "retweetCount": row.get("retweet_count"),
        "replyCount": row.get("reply_count"), "viewCount": row.get("view_count"),
        "isReply": row.get("is_reply"), "inReplyToId": row.get("in_reply_to_tweet_id"),
        "inReplyToUsername": row.get("in_reply_to_username"),
        "extendedEntities": {"media": media},
        "author": {
            "userName": user.get("username"), "name": user.get("display_name"),
            "followers": user.get("followers_count"), "statusesCount": user.get("tweets_count"),
            "createdAt": joined, "profilePicture": user.get("profile_image_url"),
        },
    }


async def _read_sorsa(route: str, payload: Dict, timeout: int) -> Dict:
    async with httpx.AsyncClient(timeout=timeout) as client:
        try:
            response = await client.post(
                f"https://api.sorsa.io/v3/{route}",
                headers={"ApiKey": MONITOR_SORSA_KEY}, json=payload, follow_redirects=False,
            )
            response.raise_for_status()
            data = response.json()
        except httpx.HTTPStatusError as exc:
            logger.warning(f"Sorsa {route} returned HTTP {exc.response.status_code}")
            return {}
        except (httpx.RequestError, ValueError):
            logger.warning(f"Sorsa {route} failed to return JSON")
            return {}
    await record_api_call("sorsa")
    return data if isinstance(data, dict) else {}


async def search_tweets(
    query: str, cursor: Optional[str] = None
) -> Tuple[List[Dict], Optional[str]]:
    if MONITOR_SORSA_KEY:
        body = {"query": query, "order": "latest"}
        if cursor:
            body["next_cursor"] = cursor
        data = await _read_sorsa("search-tweets", body, 30)
        rows = [t for t in data.get("tweets") or [] if isinstance(t, dict) and t.get("id")]
        return [_monitor_tweet(t) for t in rows], data.get("next_cursor") or None

    params: Dict = {"query": query, "queryType": "Latest"}
    if cursor:
        params["cursor"] = cursor

    async with httpx.AsyncClient(timeout=30) as client:
        try:
            response = await client.get(
                f"{BASE_URL}/twitter/tweet/advanced_search",
                params=params,
                headers=_HEADERS,
            )
            response.raise_for_status()
        except httpx.HTTPStatusError as e:
            logger.error(f"API HTTP error for '{query}': {e.response.status_code} {e.response.text}")
            return [], None
        except httpx.RequestError as e:
            logger.error(f"API request error for '{query}': {e}")
            return [], None

    data = response.json()
    tweets: List[Dict] = data.get("tweets", [])
    next_cursor: Optional[str] = data.get("next_cursor") or None
    await record_api_call("twitter")
    return tweets, next_cursor


# Global negative terms appended to every search query
_GLOBAL_EXCLUDE = (
    ' -Adani -Fico -Liberal -Conservative'
    ' -conference -expo -hiring -"looking for"'
    ' -"price prediction" -"buy signal" -ATH -ETF'
    ' -hashrate -Antminer -candle'
    ' -from:FAOclimate -from:EarthshotPrize -from:ndtv -from:SchumannBotDE'
    ' -wallpaper -cosplay -podcast -cricket -PS5 -"tip screen" -gm'
)


async def fetch_latest_tweets(query: str, max_pages: int = 1, since_hours: int = 0) -> List[Dict]:
    # Append lang:en + global negative filters
    en_query = f"{query} lang:en{_GLOBAL_EXCLUDE}"
    # Add a time window filter to avoid re-fetching already-seen tweets.
    # A 1-hour overlap (since_hours + 1) guards against any clock skew.
    if since_hours > 0:
        since_ts = int(time.time()) - (since_hours + 1) * 3600
        en_query = f"{en_query} since_time:{since_ts}"
    all_tweets: List[Dict] = []
    cursor: Optional[str] = None
    for page in range(max_pages):
        tweets, cursor = await search_tweets(en_query, cursor)
        all_tweets.extend(tweets)
        logger.debug(f"Query '{query}' page {page + 1}: got {len(tweets)} tweets")
        if not cursor:
            break
    return all_tweets


async def fetch_tweet_by_id(tweet_id: str) -> Optional[Dict]:
    """Fetch a single tweet by ID. Returns None if not found."""
    if MONITOR_SORSA_KEY:
        data = await _read_sorsa("tweet-info", {"tweet_link": tweet_id}, 15)
        return _monitor_tweet(data) if tweet_id and data.get("id") == tweet_id else None

    async with httpx.AsyncClient(timeout=15) as client:
        try:
            resp = await client.get(
                f"{BASE_URL}/twitter/tweets",
                params={"tweet_ids": tweet_id},
                headers=_HEADERS,
            )
            resp.raise_for_status()
            tweets = resp.json().get("tweets", [])
            return tweets[0] if tweets else None
        except Exception as e:
            logger.warning(f"fetch_tweet_by_id({tweet_id}) failed: {e}")
            return None


async def follow_user(username: str) -> bool:
    """Follow a Twitter user via twitterapi.io. Returns True on success."""
    if not TWITTERAPI_KEY:
        return False
    async with httpx.AsyncClient(timeout=15) as client:
        try:
            resp = await client.post(
                f"{BASE_URL}/twitter/user/follow",
                json={"userName": username},
                headers=_HEADERS,
            )
            if resp.status_code in (200, 201):
                logger.info(f"Auto-followed @{username}")
                return True
            logger.warning(f"Follow @{username} returned {resp.status_code}: {resp.text}")
            return False
        except httpx.RequestError as e:
            logger.error(f"Follow @{username} request error: {e}")
            return False


async def unfollow_user(username: str) -> bool:
    """Unfollow a Twitter user via twitterapi.io. Returns True on success."""
    if not TWITTERAPI_KEY:
        return False
    async with httpx.AsyncClient(timeout=15) as client:
        try:
            resp = await client.post(
                f"{BASE_URL}/twitter/user/unfollow",
                json={"userName": username},
                headers=_HEADERS,
            )
            if resp.status_code in (200, 201):
                logger.info(f"Unfollowed @{username}")
                return True
            logger.warning(f"Unfollow @{username} returned {resp.status_code}: {resp.text}")
            return False
        except httpx.RequestError as e:
            logger.error(f"Unfollow @{username} request error: {e}")
            return False
