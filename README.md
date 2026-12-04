
Architekturentscheidung: Eigenes Repo (earth-watch-observatory), aber optisch & strukturell mit OMW verknüpft
Ich empfehle klar ein neues, eigenes GitHub-Repository (z. B. earth-watch-observatory) statt es direkt in OMW-detailed einzubauen:
Bot-Stabilität: Dein Hyperliquid-Bot liest weather.json von OMW-detailed. Finanz-Plumbing und geopolitische/geophysikalische Feeds sollten sich gegenseitig nicht durch Ausfälle oder unterschiedliche Update-Takte beeinflussen.
Sektor-Architektur („World-in-Data“): Wenn wir von Tag 1 an dynamisch normalisierte Sektorgewichte einbauen, kannst du später Sektor für Sektor andocken (z. B. erst Ostflanke + GNSS + Erdbeben + Space Weather, später maritime Choke Points, NASA-FIRMS-Brände, Seekabel/Outages, Taiwanstraße usw.), ohne den Kern umzubauen.
Verbindung zu OMW: Im Header gibt es einen optionalen Querverweis (EWO_OMW_URL), sodass du zwischen Market Weather und Earth Watch hin- und herspringen kannst.
Was die Starter-Version direkt abdeckt (100 % Python stdlib only)
Sektor 1 – airspace_east: NATO-/Militär- und ISR-Aufklärungsdichte über Schwarzem Meer, Rumänien, Polen/Belarus und Ostsee (api.adsb.lol/v2/mil mit Fallback auf opendata.adsb.fi/api/v2/mil[1][2]), Klassifizierung nach Rolle (ISR, Tanker, Logistics, Other) + 7-Tage-Baseline-Vergleich aus history.csv.
Sektor 2 – ew_gnss: GNSS-/EW-Störungsproxy für Schwarzes Meer & Ostsee/Suwałki (api.adsb.lol/v2/point/... mit Fallback auf adsb.fi v3[2][3]) – filtert strikt auf zivile adsb_icao-Flüge und ignoriert Nächte mit < 8 Fliegern, um Fehlalarme durch Militärtransponder zu verhindern.
Sektor 3 – seismic: Globale Tektonik ≥ M4.5 der letzten 24h über USGS GeoJSON (4.5_day.geojson)[4][5].
Sektor 4 – space_weather: Geomagnetischer Kp-Index sowie NOAA R/S/G-Skalen (services.swpc.noaa.gov)[6][7].
Sektor 5 (optional) – ua_alerts: Ukraine-Luftalarme über api.alerts.in.ua/v1/alerts/active.json[8], sobald ein kostenloses Secret EWO_ALERTS_TOKEN gesetzt ist. Ohne Token bleibt der Sektor deaktiviert und die übrigen Gewichte werden automatisch auf 100 % normalisiert.
Lizenz-Hinweis: adsb.lol-Daten stehen unter ODbL 1.0[9] – die Attribution ist im HTML-Footer, Text-Output und README.md bereits enthalten.
