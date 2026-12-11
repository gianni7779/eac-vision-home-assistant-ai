# EAC Vision AI per Home Assistant su mini PC

Repository separato per installare **EAC Vision AI Home Assistant** dallo Store delle app di Home Assistant.

> **Solo mini PC x86-64 (`amd64`) con Home Assistant OS o Supervised.** Questa edizione esegue il modello AI sul mini PC: la decodifica video usa la GPU Intel/AMD quando c'è, il modello gira sulla CPU. Per Raspberry Pi 4 usa [EAC Vision senza AI](https://github.com/gianni7779/eac-vision-home-assistant). Non installare entrambe le edizioni sullo stesso HA registrando le stesse telecamere: creerebbero due registrazioni e due flussi di analisi.

## Installazione

1. In Home Assistant apri **Impostazioni → App → Store → ⋮ → Repository**.
2. Aggiungi `https://github.com/gianni7779/eac-vision-home-assistant-ai`.
3. Installa **EAC Vision AI Home Assistant** e avviala.
   Se è già installata, aggiorna il repository dallo Store e poi l'app alla versione più recente disponibile.
4. Aggiungi prima le camere all'integrazione **ONVIF** di Home Assistant; EAC Vision le importerà automaticamente.
5. Monta disco o NAS sotto `/media`, apri la dashboard e imposta la cartella dell'archivio.
6. Le registrazioni nuove hanno l'orario giusto da sole. Solo se sul disco restano registrazioni fatte
   fino al 10 dicembre 2026 (versioni fino alla 0.2.11) con l'orario in avanti rispetto all'orologio a
   schermo delle telecamere, imposta **Correzione orario registrazioni vecchie** in Impostazioni →
   Rilevamento AI (di solito 5–15 secondi con le camere Wi-Fi): le app mostreranno l'orario vero di
   quei fotogrammi e gli eventi si apriranno nel punto giusto. L'impostazione sparisce da sola quando
   quelle registrazioni vengono cancellate.

## Funzioni

- Una telecamera staccata (spenta o senza rete) appare come **Telecamera offline** nelle app collegate (iPhone, Android, Fire TV, PC, TV) al posto di un errore, e l'AI la salta finché non torna.
- Audio e video delle registrazioni seguono il ritmo regolare con cui la telecamera riprende, anche se consegna i pacchetti a gruppi e in ritardo: niente video che trema e niente audio fuori tempo.
- Dashboard delle camere selezionate, con fotogramma completo, vista singola, audio compatibile e schermo intero. Nella vista Telecamere premi **Sposta** per riordinare: tocca una camera e poi la nuova posizione, oppure trascinala su PC. Premi **Fine** quando hai terminato. L'ordine resta salvato e viene condiviso con le app collegate.
- Live condiviso tramite go2rtc e registrazione continua H24 senza ricodificare il video. Se il profilo ONVIF della telecamera fornisce audio, viene incluso nei nuovi file MP4 in AAC; le impostazioni mostrano se l'ultima registrazione contiene la traccia audio. Timeline giornaliera con anteprima video, audio, velocità 0,5×–4×, zoom e picchi del volume audio nei tratti registrati. I picchi sono rosa, distinti dagli eventi persona arancioni. I segmenti si chiudono ogni circa 30 secondi; la durata esatta dipende dai fotogrammi chiave della telecamera. Il collegamento dagli eventi aspetta il segmento corretto e lo apre automaticamente. I file H.265 marcati `hev1` vengono preparati come `hvc1` su richiesta per iPhone, senza ricodificare il video.
- I segmenti con timestamp RTSP saltati vengono riparati su richiesta in una cache separata, preservando gli MP4 originali e il video codificato. La riparazione vale anche per le registrazioni già salvate.
- Se il profilo principale è senza audio ma il profilo ONVIF leggero dell'AI contiene il microfono, le nuove registrazioni uniscono il video principale a quell'audio AAC. Un'interruzione del profilo leggero non deve fermare il video H24. I file già registrati senza traccia audio restano senza audio.
- **YOLOX Tiny**, lo stesso modello ONNX della versione PC: riconosce persone, veicoli e animali dopo un controllo del movimento. I rilevamenti di persona con affidabilità sotto il 60% richiedono movimento nel riquadro e spostamento del riquadro stesso, così un ventilatore che gira nello stesso punto non produce eventi ripetuti. Sensibilità e categorie regolabili per camera.
- Eventi AI con istantanea, filtro per camera/tipo, segni colorati sulla barra delle registrazioni (persone arancione, animali verde, veicoli viola), collegamento alla registrazione, evento `eac_vision_ai` nel bus di Home Assistant per le automazioni e API compatibile con i client EAC Vision. Il modello è elaborato sulla CPU; per impostazione predefinita tutte le camere configurate possono essere analizzate (il limite resta regolabile fino a 16), scegliere la frequenza dei controlli a riposo per ciascuna e disattivare «Rileva» se il mini PC rallenta. La registrazione H24 resta attiva per le camere con AI disattivata.
- Notifiche per persone, animali e veicoli anche con EAC Vision chiusa: nelle app iPhone/Android scegli il dispositivo `notify.mobile_app_*` di Home Assistant Companion, i tipi di evento e prova l'invio. Le notifiche arrivano tramite l'app Home Assistant installata sul telefono.
- Registrazioni cancellate automaticamente: 3 giorni sulle nuove installazioni, pulizia ogni 5 minuti, limite GB facoltativo e riserva di spazio sul disco/NAS. In Registrazioni puoi proteggere un giorno per una camera: quei filmati non vengono cancellati per età o spazio fino a quando togli la protezione. Le protezioni attive sono visibili anche in Impostazioni → Archivio.
- Impostazioni con spazio occupato, memoria e CPU del servizio; codice client breve o personalizzato; nomi delle camere nascondibili nel live.
- Collegamento dei client da casa con IP locale/porta 8767, o fuori casa tramite Tailscale. DuckDNS richiede un proxy HTTPS che inoltri `/eacnvr/` e i WebSocket.

L'AI non modifica i video H24. Il decoder (GPU VA-API se disponibile, altrimenti CPU) passa fotogrammi 640×360 a 3 fps al controllo del movimento, con un solo lavoratore ONNX Runtime. Se l'immagine è completamente ferma l'AI fa solo un controllo di sicurezza ogni 10 secondi; al primo cambiamento torna al ritmo normale. Gli oggetti piccoli o lontani vengono riguardati ingranditi (secondo sguardo) prima di creare un evento, e i veicoli parcheggiati non aprono eventi. A riposo ogni camera viene analizzata ogni 1,5 secondi per impostazione predefinita; puoi scegliere 2,5 o 4 secondi per ridurre il carico CPU, accettando il rischio di perdere passaggi brevi. Se ONVIF offre un profilo secondario di almeno 640×360 e non oltre 1280×720, l'AI lo prova e usa quello; live e registrazione H24 rimangono sul profilo principale. Se il profilo secondario fallisce o la registrazione segnala un errore, l'AI torna automaticamente al principale. Il riquadro di ogni camera mostra il profilo usato, i fotogrammi ricevuti e le analisi effettuate. Se la memoria disponibile scende sotto 768 MB l'analisi si sospende temporaneamente. La velocità e il numero di camere sostenibili dipendono dal mini PC, dai codec, dal bitrate e dal NAS.

La pipeline AI viene provata automaticamente su un [video campione di OpenCV con persone](https://github.com/opencv/opencv/blob/master/samples/data/vtest.avi): il test attraversa rilevamento del movimento, modello ONNX e creazione dell'evento `persona`. Nelle Impostazioni AI, per ogni camera, i contatori mostrano fotogrammi, analisi e persone nel fotogramma. Questo test non sostituisce la prova sul flusso della tua telecamera.

Gli eventi vengono conservati almeno 7 giorni nei dati dell'app, mentre le registrazioni seguono i giorni impostati per l'archivio. Il modello e la licenza Apache 2.0 di YOLOX sono inclusi in `eac_vision_ai/ai/`.

Se è in corso il recupero degli eventi da registrazioni già esistenti, l'add-on salva un punto di avanzamento ogni dieci clip e riprende automaticamente dopo un riavvio. La scansione usa una priorità CPU bassa e una pausa fra clip per lasciare risorse alla registrazione live. Gli eventi recuperati compaiono con la data e l'ora originali, senza inviare notifiche retroattive.

## Collegamento alle app

In **Impostazioni → PC, TV e telefono** copia il codice client e inserisci nell'app l'indirizzo del mini PC HA e la porta **8767**. Su Tailscale usa l'IP `100.x.y.z` del mini PC. Il percorso `/eacnvr/info` risponde senza codice per verificare che il servizio sia raggiungibile. Non aprire la porta 8767 direttamente su Internet.

L'edizione AI ha uno slug diverso da quella senza AI e conserva impostazioni proprie. I file video dell'altra edizione non vengono copiati automaticamente.
