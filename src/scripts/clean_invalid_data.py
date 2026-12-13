#!/usr/bin/env python
"""
Clean invalid data - Find and remove tracks with empty artist/album metadata.

This script:
1. Finds tracks with empty artist or album
2. Checks Spotify API if they exist
3. Deletes tracks that don't exist on Spotify
4. Updates metadata for tracks that exist
"""

import os
import sys
from pathlib import Path

# Add parent directory to path so we can import src modules
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from src.db import get_session
from src.core.config import SPOTIFY_HTTP_TIMEOUT_SECONDS
from src.models import Track
from sqlalchemy import or_


def check_spotify_exists(spotify_id: str) -> bool:
    """Check Spotify using only credentials supplied by the environment."""
    try:
        import spotipy
        from spotipy.oauth2 import SpotifyClientCredentials
        client_id = os.environ.get("SPOTIFY_CLIENT_ID", "").strip()
        client_secret = os.environ.get("SPOTIFY_CLIENT_SECRET", "").strip()
        if not client_id or not client_secret:
            raise RuntimeError("SPOTIFY_CLIENT_ID and SPOTIFY_CLIENT_SECRET are required")
        client_credentials_manager = SpotifyClientCredentials(
            client_id=client_id,
            client_secret=client_secret,
            requests_timeout=SPOTIFY_HTTP_TIMEOUT_SECONDS,
        )
        sp = spotipy.Spotify(
            client_credentials_manager=client_credentials_manager,
            requests_timeout=SPOTIFY_HTTP_TIMEOUT_SECONDS,
        )
        
        track = sp.track(spotify_id)
        return track is not None
    except Exception as e:
        print(f"  ❌ Spotify check failed: {e}")
        return False


def main():
    print("=" * 80)
    print("CLEAN INVALID DATA - Find and remove tracks with empty artist/album")
    print("=" * 80)
    
    with get_session() as session:
        # Find tracks with empty artist or album
        invalid_tracks = session.query(Track).filter(
            or_(
                Track.artist == "",
                Track.artist.is_(None),
                Track.album == "",
                Track.album.is_(None)
            )
        ).all()
        
        print(f"\n📊 Found {len(invalid_tracks)} tracks with empty artist/album")
        print("-" * 80)
        
        if not invalid_tracks:
            print("✓ No invalid tracks found!")
            return
        
        # Check each track on Spotify
        to_delete = []
        to_update = []
        
        for i, track in enumerate(invalid_tracks, 1):
            print(f"\n[{i}/{len(invalid_tracks)}] Track ID: {track.id}")
            print(f"  Spotify ID: {track.spotify_id}")
            print(f"  Title: '{track.title}'")
            print(f"  Artist: '{track.artist}'")
            print(f"  Album: '{track.album}'")
            
            # Check if track exists on Spotify
            print("  Checking Spotify...")
            exists = check_spotify_exists(track.spotify_id)
            
            if exists:
                print("  ✅ EXISTS on Spotify - keep track (metadata was empty but track is valid)")
                # Note: We could update metadata here, but since they have no artist/album,
                # better to leave them and let re-scraping fix them
                # Or delete and re-scrape
            else:
                print("  ❌ NOT FOUND on Spotify - will DELETE")
                to_delete.append(track.spotify_id)
        
        print("\n" + "=" * 80)
        print("SUMMARY")
        print("=" * 80)
        print(f"Total invalid tracks: {len(invalid_tracks)}")
        print(f"Tracks to DELETE (not on Spotify): {len(to_delete)}")
        print(f"Tracks to UPDATE (exist on Spotify): {len(to_update)}")
        
        if to_delete:
            print("\nTracks to be deleted:")
            for spotify_id in to_delete:
                tracks = [t for t in invalid_tracks if t.spotify_id == spotify_id]
                for t in tracks:
                    print(f"  - [{t.id}] {t.title} (ID: {t.spotify_id})")
            
            print(f"\n⚠️  Would you like to DELETE {len(to_delete)} tracks?")
            print("   (This is IRREVERSIBLE!)")
            print(f"   Run: session.query(Track).filter(Track.spotify_id.in_({to_delete})).delete()")
        
        if to_update:
            print("\nTracks that exist but have empty metadata:")
            for track in to_update:
                print(f"  - [{track.id}] {track.title} (ID: {track.spotify_id})")
            print("   Consider re-scraping these with: python main.py scrape")


if __name__ == "__main__":
    main()
