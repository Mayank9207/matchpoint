import { useEffect, useRef, useState } from "react";
import useGoogleMaps from "../hooks/useGoogleMaps";
import { SAVED_LOCATION_KEY as SAVED_KEY } from "../utils/savedLocation";

// Before anything is chosen, show all of India and no pin.
const OVERVIEW = { center: { lat: 20.5937, lng: 78.9629 }, zoom: 4 };
const PICKED_ZOOM = 13;

// Dark to match the page, but with light, outlined labels so streets and
// areas stay readable. Sports venues keep their labels; other businesses
// are hidden to cut clutter.
const MAP_STYLE = [
  { elementType: "geometry", stylers: [{ color: "#1c1c1f" }] },
  { elementType: "labels.text.fill", stylers: [{ color: "#e8e4d8" }] },
  { elementType: "labels.text.stroke", stylers: [{ color: "#09090b" }, { weight: 3 }] },
  { featureType: "administrative.locality", elementType: "labels.text.fill", stylers: [{ color: "#ffffff" }] },
  { featureType: "administrative.neighborhood", elementType: "labels.text.fill", stylers: [{ color: "#cfcab9" }] },
  { featureType: "poi", elementType: "labels", stylers: [{ visibility: "off" }] },
  { featureType: "poi.park", elementType: "geometry", stylers: [{ color: "#1f3324" }] },
  { featureType: "poi.sports_complex", elementType: "geometry", stylers: [{ color: "#2c3a1a" }] },
  { featureType: "poi.sports_complex", elementType: "labels", stylers: [{ visibility: "on" }] },
  { featureType: "road", elementType: "geometry", stylers: [{ color: "#38383d" }] },
  { featureType: "road.arterial", elementType: "geometry", stylers: [{ color: "#4a4a51" }] },
  { featureType: "road.highway", elementType: "geometry", stylers: [{ color: "#66666e" }] },
  { featureType: "transit", stylers: [{ visibility: "off" }] },
  { featureType: "water", elementType: "geometry", stylers: [{ color: "#0f2a3a" }] },
  { featureType: "water", elementType: "labels.text.fill", stylers: [{ color: "#8fb3c9" }] },
];

// Classic teardrop pin; its tip sits on the chosen point.
const PIN_PATH = "M12 0C5.4 0 0 5.4 0 12c0 9 12 24 12 24s12-15 12-24C24 5.4 18.6 0 12 0z";

function formatCoord(value, positive, negative) {
  return `${Math.abs(value).toFixed(4)}° ${value >= 0 ? positive : negative}`;
}

function pinIcon(google, color) {
  return {
    path: PIN_PATH,
    fillColor: color,
    fillOpacity: 1,
    strokeColor: "#09090b",
    strokeWeight: 2,
    scale: 1.25,
    anchor: new google.maps.Point(12, 36),
  };
}

const sameSpot = (a, b) => !!a && !!b && a.lat === b.lat && a.lng === b.lng;

/**
 * Real map for choosing where a squad plays from. The user can search a
 * place, use the device location, tap the map, or drag the pin. Reports
 * `{ lat, lng }` through `onChange`; `value` null means nothing chosen yet.
 */
export default function LocationPicker({ value, onChange, onPlaceName, accentHex, radiusMeters }) {
  const { googleReady, google, loadError, geocodeText, reverseGeocode } = useGoogleMaps();
  const mapDivRef = useRef(null);
  const mapRef = useRef(null);
  const markerRef = useRef(null);
  const circleRef = useRef(null);
  const valueRef = useRef(value);
  const panNextRef = useRef(false);
  const onChangeRef = useRef(onChange);
  const describeRef = useRef(null);
  const onPlaceNameRef = useRef(onPlaceName);

  const [query, setQuery] = useState("");
  const [searching, setSearching] = useState(false);
  const [locating, setLocating] = useState(false);
  const [notice, setNotice] = useState("");
  const [place, setPlace] = useState(null); // { spot, label } for the last described point

  // Name the chosen point ("HSR Layout, Bengaluru") so users needn't read coordinates.
  const describe = async (spot) => {
    if (!spot) return;
    try {
      const res = await reverseGeocode(spot);
      const c = res?.components || {};
      const short = [c.locality, c.city].filter(Boolean).join(", ");
      const label = short || res?.formattedAddress || "";
      setPlace({ spot, label });
      onPlaceNameRef.current?.(label);
    } catch {
      setPlace({ spot, label: "" });
    }
  };

  // Map listeners are attached once, so they read the latest values through refs.
  useEffect(() => {
    valueRef.current = value;
    onChangeRef.current = onChange;
    describeRef.current = describe;
    onPlaceNameRef.current = onPlaceName;
  });

  const choose = (spot, { pan }) => {
    panNextRef.current = pan;
    setNotice("");
    onChangeRef.current(spot);
    describe(spot);
  };

  // Build the map once the SDK is loaded.
  useEffect(() => {
    if (!googleReady || !mapDivRef.current || mapRef.current) return;
    const start = valueRef.current;
    const map = new google.maps.Map(mapDivRef.current, {
      center: start || OVERVIEW.center,
      zoom: start ? PICKED_ZOOM : OVERVIEW.zoom,
      styles: MAP_STYLE,
      backgroundColor: "#09090b",
      disableDefaultUI: true,
      zoomControl: true,
      fullscreenControl: true,
      clickableIcons: false,
      gestureHandling: "cooperative",
    });
    const marker = new google.maps.Marker({
      map,
      position: start,
      visible: !!start,
      draggable: true,
      title: "Drag to adjust",
    });
    const circle = new google.maps.Circle({
      map,
      center: start,
      visible: !!start,
      clickable: false,
      strokeWeight: 1.5,
      strokeOpacity: 0.8,
      fillOpacity: 0.08,
    });
    const fromEvent = (e) => ({ lat: e.latLng.lat(), lng: e.latLng.lng() });
    map.addListener("click", (e) => {
      panNextRef.current = false;
      onChangeRef.current(fromEvent(e));
      describeRef.current(fromEvent(e));
    });
    marker.addListener("dragend", (e) => {
      panNextRef.current = false;
      onChangeRef.current(fromEvent(e));
      describeRef.current(fromEvent(e));
    });
    mapRef.current = map;
    markerRef.current = marker;
    circleRef.current = circle;
    if (start) describeRef.current(start);
  }, [googleReady, google]);

  // Keep pin, radius and colour in step with the chosen point.
  useEffect(() => {
    const map = mapRef.current;
    if (!map || !google) return;
    markerRef.current.setIcon(pinIcon(google, accentHex));
    circleRef.current.setOptions({ radius: radiusMeters, strokeColor: accentHex, fillColor: accentHex });
    if (!value) return;
    markerRef.current.setPosition(value);
    markerRef.current.setVisible(true);
    circleRef.current.setCenter(value);
    circleRef.current.setVisible(true);
    if (panNextRef.current) {
      map.panTo(value);
      map.setZoom(PICKED_ZOOM);
      panNextRef.current = false;
    }
  }, [value, accentHex, radiusMeters, google, googleReady]);

  const locate = () => {
    if (!navigator.geolocation) {
      setNotice("This browser can't share your location. Search for a place instead.");
      return;
    }
    setLocating(true);
    navigator.geolocation.getCurrentPosition(
      (pos) => {
        const spot = { lat: pos.coords.latitude, lng: pos.coords.longitude };
        try {
          localStorage.setItem(SAVED_KEY, JSON.stringify({ ...spot, savedAt: Date.now() }));
        } catch {
          // storage full or blocked: still use the location this time
        }
        setLocating(false);
        choose(spot, { pan: true });
      },
      () => {
        setLocating(false);
        setNotice("Location access was blocked. Search for a place or tap the map instead.");
      },
      { enableHighAccuracy: true, timeout: 10000, maximumAge: 60000 },
    );
  };

  const search = async (e) => {
    e.preventDefault();
    const text = query.trim();
    if (!text) return;
    setSearching(true);
    try {
      const hit = await geocodeText(text);
      if (hit) {
        choose({ lat: hit.lat, lng: hit.lng }, { pan: true });
      } else {
        setNotice(`No place found for "${text}". Try an area and city, e.g. "Baner, Pune".`);
      }
    } catch {
      setNotice("Search isn't working right now. Use your location or tap the map.");
    } finally {
      setSearching(false);
    }
  };

  const placeLabel = value && sameSpot(place?.spot, value) ? place.label : "";
  const radiusKm = Math.round(radiusMeters / 1000);
  const btn = {
    flex: "0 0 auto", cursor: "pointer", fontFamily: "'JetBrains Mono',monospace", fontSize: "12px",
    fontWeight: 800, letterSpacing: "0.06em", textTransform: "uppercase", padding: "10px 12px",
    border: "2px solid var(--ink)",
  };

  return (
    <div style={{ display: "flex", flexDirection: "column", height: "100%", minHeight: "420px" }}>
      <div style={{ padding: "14px 16px 12px", borderBottom: "1px solid var(--haze)", background: "var(--void)" }}>
        <div style={{ fontSize: "13px", fontWeight: 800, letterSpacing: "0.12em", textTransform: "uppercase", color: "var(--surface)" }}>
          Where do you want to play?
        </div>
        <div style={{ fontSize: "12px", lineHeight: 1.5, color: "#a8a49a", marginTop: "4px" }}>
          Search the area or use your location, then tap or drag the pin onto the ground or court.
        </div>
        <form onSubmit={search} style={{ display: "flex", gap: "8px", marginTop: "10px", flexWrap: "wrap" }}>
          <input
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder="Search area, e.g. HSR Layout, Bengaluru"
            aria-label="Search for an area"
            style={{ flex: "1 1 200px", minWidth: 0, fontFamily: "'JetBrains Mono',monospace", fontSize: "13px", color: "var(--surface)", background: "#151517", border: "1px solid var(--haze)", padding: "10px 12px", outline: "none" }}
          />
          <button type="submit" disabled={searching || !googleReady} style={{ ...btn, background: "var(--surface)", color: "var(--ink)", opacity: searching || !googleReady ? 0.6 : 1 }}>
            {searching ? "Searching…" : "Search"}
          </button>
          <button type="button" onClick={locate} disabled={locating} style={{ ...btn, background: accentHex, color: "var(--ink)", opacity: locating ? 0.6 : 1 }}>
            {locating ? "Locating…" : "⌖ My location"}
          </button>
        </form>
      </div>

      <div style={{ position: "relative", flex: "1 1 auto", minHeight: "260px" }}>
        <div ref={mapDivRef} style={{ position: "absolute", inset: 0, background: "var(--void)" }} />

        {loadError && (
          <div style={{ position: "absolute", inset: 0, display: "flex", alignItems: "center", justifyContent: "center", padding: "24px", textAlign: "center", fontSize: "13px", lineHeight: 1.6, color: "#a8a49a" }}>
            The map couldn't load ({loadError}).<br />Use “My location” to set where you'll play.
          </div>
        )}

        {!loadError && !value && (
          <div style={{ position: "absolute", left: "50%", top: "50%", transform: "translate(-50%,-50%)", maxWidth: "280px", padding: "14px 16px", background: "rgba(9,9,11,0.88)", border: `1px solid ${accentHex}`, textAlign: "center", fontSize: "12px", lineHeight: 1.6, color: "var(--surface)", pointerEvents: "none" }}>
            No venue yet.<br />Search, use your location, or tap anywhere on the map.
          </div>
        )}
      </div>

      <div style={{ borderTop: "2px solid var(--ink)", background: "var(--void)", padding: "12px 16px", display: "flex", flexDirection: "column", gap: "4px" }}>
        <div style={{ fontSize: "10px", fontWeight: 800, letterSpacing: "0.16em", textTransform: "uppercase", color: "#8a867c" }}>
          Venue location
        </div>
        <div style={{ fontSize: "15px", fontWeight: 800, color: value ? accentHex : "#8a867c" }}>
          {value ? placeLabel || "Pinned on the map" : "Not set"}
        </div>
        {value && (
          <div style={{ fontSize: "11px", color: "#a8a49a" }}>
            {formatCoord(value.lat, "N", "S")} · {formatCoord(value.lng, "E", "W")} · squads within {radiusKm} km can join you here
          </div>
        )}
        {notice && <div role="status" style={{ fontSize: "12px", color: "var(--oni)" }}>{notice}</div>}
      </div>
    </div>
  );
}
