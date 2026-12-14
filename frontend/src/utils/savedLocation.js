// Shared with Matches.jsx: the device location the user last allowed.
export const SAVED_LOCATION_KEY = "user_location";

export function readSavedLocation() {
  try {
    const saved = JSON.parse(localStorage.getItem(SAVED_LOCATION_KEY) || "null");
    if (saved && Number.isFinite(saved.lat) && Number.isFinite(saved.lng)) {
      return { lat: saved.lat, lng: saved.lng };
    }
  } catch {
    // unreadable storage: start without a location
  }
  return null;
}
