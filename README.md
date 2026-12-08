# EON TV Telemach BH — Dispatcharr Plugin

Namjenski Dispatcharr plugin i stream wrapper prilagođen isključivo za **Telemach BH (`telemach-ba`)**. Povlači dostupne TV kanale (i po želji radio stanice), generiše lokalni M3U (`channels.m3u`) i XMLTV vodič (`epg.xml`), te dinamički rješava EON streamove i timeshift/catch-up zahtjeve kroz lokalni HLS proxy i `ffmpeg_wrapper.py`.

## Šta radi plugin

* **Fokus na `telemach-ba`:** Zaključan na Telemach BH EON API bez suvišnih provajdera i opcija.
* **Radio podrška (`include_radio`):** Opcioni uvoz dostupnih radio stanica u listu kanala.
* **Catch-up / TV unazad (`enable_catchup` + `?start={utc}`):** Upisuje `catchup-days="7"` i `catchup-source` na kanale sa podrškom, a wrapper prosleđuje `start` timestamp i koristi `timeshift_servers` kada je zatražen povratak unazad.
* **XMLTV EPG:** Generiše programski vodič (do 7 dana) sa naslovom, opisom, kategorijom i logotipima.
* **Akcije u pluginu:** `Check status`, `Test connection`, `Sync channels`, `Sync EPG`, `Sync all` i `Clear EON session`.

## Kako instalirati

1. Skini ZIP paket [eon-dispatcharr-plugin.zip](https://github.com/devbeno/eon-dispatcharr-plugin/releases/latest/download/eon-dispatcharr-plugin.zip).
2. U Dispatcharr-u otvori **Plugins** i uradi **upload / import** tog ZIP fajla.
3. Omogući plugin (**EON TV Telemach BH**).

## Kako podesiti

1. Otvori podešavanja plugina **EON TV Telemach BH**.
2. Unesi **EON username** i **EON password**.
3. Po želji podesi:
   * **Include radio channels** (`true` / `false`)
   * **Enable catch-up tags (7 days)** (`true` / `false`)
   * **Hide unsubscribed channels** (`true` / `false`)
   * **EPG days** (`1`–`7`)
   * **Auto sync interval (hours)** (`0` za isključeno)
   * **Stream profile** (`coreStreamId` override po potrebi)
   * **Device serial** (fiksni serial da registracija uređaja preživi reset sesije)
4. Pokreni **Test connection**, zatim **Check status** i na kraju **Sync all**.

## Napomena

Plugin je namijenjen pristupu pretplati koju već posjeduješ na uređajima i klijentima koje sam konfigurišeš. Catch-up i radio zavise od toga šta tačno EON API i timeshift serveri vraćaju za tvoj nalog u datom trenutku.
