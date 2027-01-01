## 0.2.74

Vicino al bordo della zona, un singolo rilevamento di persona richiede conferma in un altro fotogramma interno. Nessuna analisi aggiuntiva. Resta attivo il riconoscimento rapido lontano dal bordo.

Per confermare una persona il rilevatore usa il movimento nel suo riquadro e dà precedenza a chi si muove rispetto a sagome ferme. Mantiene la conferma rapida dei passaggi vicini e riutilizza la mappa di movimento già disponibile, senza aumentare la frequenza delle analisi AI.

## 0.2.73

Nelle registrazioni i rilevamenti sono in una sola fila sotto il video. Puoi scorrerli di lato, filtrarli per tipo e saltare al primo, al precedente, al successivo o all’ultimo senza spostare la pagina. La sezione Eventi AI rimane invariata.

## 0.2.72

Gli avvisi di rilevamento aggiornano la campanella nella barra superiore senza coprire le dirette. Aprila per vedere gli ultimi 30 avvisi, andare alla diretta o rivedere la registrazione. Le immagini si caricano solo su richiesta. Lo storico completo resta in Eventi AI.

## 0.2.71

Indice delle registrazioni più compatto, lettura degli orari in un solo passaggio e barra web alleggerita. Conservazione e formati video invariati.

## 0.2.70

La Centrale mostra registrazioni, audio e ultima analisi. Aree, accessi revocabili, quattro profili antifurto e ricerca per giorno e tipo. Solo zone continua ad attivare Notte. Gli avvisi di guasto persistenti compaiono nella campanella. Le app compatibili possono scaricare i pacchetti preparati dall’amministratore.

Archivio con indice temporaneo invalidato a ogni variazione della cartella. Video e rilevamenti si caricano separatamente. Nessun nuovo modello sul registratore.

## 0.2.69

Libreria MP3 condivisa tra web, telefoni, tablet e PC. I brani salvati restano sul server dopo il riavvio. La riproduzione parte solo su richiesta, controlla il volume delle camere compatibili e lascia la precedenza all'antifurto. Limiti di 25 MB e 15 minuti per brano, 100 file e 500 MB totali.

Lo script di Home Assistant può riservare alcune camere alla sirena integrata. Su queste camere il server lascia libero l'altoparlante e previene la sovrapposizione di un tono locale. Il controllo silenzioso distingue le associazioni delle sirene integrate da quelle dei toni in rete locale.

## 0.2.68

Lo script aggiornato di Home Assistant può assegnare alle telecamere due suoni locali diversi, con un limite comune di un minuto. Ferma tutte interrompe le sessioni locali anche durante la preparazione. Il controllo della mappatura è silenzioso. Corretto anche il modulo di prima configurazione delle fotocamere generiche.

## 0.2.67

Le plance di Home Assistant possono riutilizzare i live di EAC Vision tramite entità aggiuntive in sola lettura. Ogni collegamento richiede una chiave dedicata alla singola camera sulla rete interna delle app. La plancia riceve video e audio dal registratore e lascia libero l’altoparlante per Parla, MP3 e allarme. I profili ONVIF, i sensori e le zone esistenti restano invariati.

## 0.2.66

Se una camera rifiuta la voce, il pannello web offre una verifica silenziosa durante un riavvio manuale da Home Assistant. La pausa riguarda la sola camera selezionata e scade entro 79 secondi. EAC sospende anche le richieste HLS già aperte e non riavvia la telecamera autonomamente.

## 0.2.65

Il lettore MP3 prepara le uscite prima di far partire il brano e mostra lo scarto tra i primi invii del server. I ritardi degli altoparlanti possono variare. Per le telecamere che rifiutano la voce locale viene verificata anche l’uscita ISAPI. Solo spuntando la casella per il singolo brano si può usare il cloud EZVIZ in caso di indisponibilità locale. Il collegamento sperimentale può comportare minore riservatezza, ritardi e brevi interruzioni al rinnovo delle chiamate. Le sirene mantengono i propri suoni.

## 0.2.64

Dal pannello web o da Home Assistant si può scegliere un MP3 e inviarlo alle telecamere con un comando esplicito. Il lettore mostra lo stato di ogni uscita e permette di fermare la musica. L’antifurto ha la precedenza e mantiene i suoi suoni.

## 0.2.63

La verifica locale usa una breve sequenza AAC di silenzio digitale per evitare sessioni vocali vuote. La pausa diagnostica manuale chiude anche i lettori della sola telecamera scelta e scade da sola. Se una chiamata viene rifiutata, il pannello segnala la fase del rifiuto. Il controllo della voce non viene eseguito automaticamente.

## 0.2.62

Parla e il suono di supporto alle sirene usano la voce locale EZVIZ sulle telecamere associate. Le chiamate sono indipendenti, con priorità all'allarme e chiusura del canale a fine utilizzo. Se una camera rifiuta l'apertura si può usare il ritorno ONVIF prima di inviare audio. Nessuna ripetizione del messaggio dopo un invio anche parziale. Le anteprime non aprono la voce.

## 0.2.61

Parla verifica prima il solo audio. Se il profilo principale non offre un canale di ritorno, EAC verifica anche il profilo secondario dello stesso dispositivo senza interrompere le registrazioni. In Configura, la verifica della voce LAN apre e chiude la chiamata senza inviare audio. Le prove sonore restano manuali.

## 0.2.60

Da Configura puoi controllare separatamente il volume locale EZVIZ e quello ONVIF. Le prove tramite Parla, sirena nativa e, dove supportata, voce EZVIZ LAN sono azioni distinte. Ogni prova riguarda una sola telecamera e termina dopo tre secondi. Il cloud può ritardare lo stop. Le app non riaprono il canale di ritorno a ogni scadenza quando il formato è già noto. Dopo un errore il comando successivo ripete la verifica senza riprodurre due volte lo stesso messaggio.

## 0.2.59

Verifica canale e volume legge la scala dell’altoparlante. Se la telecamera permette di regolarlo, puoi impostare il volume da Configura. Il livello viene riletto dopo la modifica. Nessuna modifica automatica del volume.

## 0.2.58

Sul web e in Home Assistant, se una telecamera cade o si ricollega si aggiorna solo il suo riquadro. Verifica canale e volume controlla anche il livello di uscita locale quando la telecamera lo espone tramite ONVIF.

## 0.2.57

Parla e sirena usano una sessione ONVIF separata dalla diretta e dalla registrazione. Audio PCMU in pacchetti da 20 ms. La prova controlla il contatore dei pacchetti in uscita. In Configura puoi verificare il canale senza emettere suoni e leggere il volume dell’allarme se EZVIZ lo comunica.

## 0.2.56

Canale ONVIF separato su richiesta quando Parla non compare sul live. Nuovo tentativo una sola volta se il dispositivo rifiuta esplicitamente l’invio. La prova sonora ha una conferma interna e indica eventuali errori.

## 0.2.55

Sulle cam con audio bidirezionale, EAC Vision accompagna l’attivazione della sirena EZVIZ con un segnale sul canale Parla. Arresto manuale e durata limitata. In Configura puoi provare un solo altoparlante per tre secondi senza attivare l’antifurto.

## 0.2.54

Confronto della posizione dei veicoli tra fotogrammi per ridurre gli avvisi sulle auto parcheggiate, anche dopo un riavvio e quando passa una persona. In presenza di più auto l’anteprima privilegia quella in movimento.

## 0.2.53

Audio in diretta su richiesta con AAC per i telefoni, senza ricodificare il video. La vista web apre la telecamera con audio quando il browser lo consente. Comando Sirene sul web e nelle app per avviare un minuto o fermare subito il ciclo configurato in Home Assistant tramite script.eac_vision_sirene.

## 0.2.52

Anteprima rapida della telecamera selezionata mentre si collega il video principale. Il server riusa l'immagine già decodificata e la prepara solo su richiesta, senza nuovi processi video. La vista web interrompe anche i flussi MJPEG nascosti.

## 0.2.51

Le dirette MJPEG piccole passano al profilo leggero anche quando diventa disponibile dopo l'avvio. Gli schermi con lo stesso formato condividono la conversione. Le registrazioni e i rilevamenti restano invariati.

## 0.2.50

Con Solo zone attivo il filtro precede tracciamento, verifiche aggiuntive e salvataggio. I rilevamenti esterni sono esclusi. Le telecamere senza zona mantengono la copertura completa. Lo storico preesistente rimane disponibile.

## 0.2.49

Lo storico conserva anche i rilevamenti fuori zona. Rilevamenti Solo zone raccoglie le persone rilevate con la protezione attiva nelle aree selezionate o sull'intera immagine delle telecamere senza zona. Avvisi e sensori usano la stessa regola durante la protezione.

## 0.2.48

Avvisi simultanei con cursore persistente, coda web e invii Companion per evento e dispositivo con recupero automatico.

## 0.2.47

- Verifica per camera sia l'avanzamento dei fotogrammi sia la chiusura di MP4 con campioni video.
- Ripristina la singola registrazione ferma. Se necessario usa il profilo secondario per dieci minuti.
- Mostra l'ultimo video verificato e il profilo di emergenza nelle impostazioni.

## 0.2.46

- Avvisi Solo zone nelle app e nel pannello web.

## 0.2.44

- Zone poligonali modificabili con trascinamento dei vertici, dei lati e dell’intera area. Le vecchie zone rettangolari restano valide.
- Quattro sensori binari Home Assistant per telecamera, alimentati dai rilevamenti filtrati.

## 0.2.43

- Un interruttore Solo zone AI sul server, sui visori e in Home Assistant. Le telecamere senza zona mantengono il rilevamento sull'intera immagine.

## 0.2.42

- Impostazioni AI con zona rettangolare indipendente per telecamera. Il filtro si applica prima della creazione degli eventi e delle notifiche. Le registrazioni restano integrali.

## 0.2.41

- Contatori di stabilità nel pannello AI. Conferme fino a 6 s anche con carico alto. Scansioni periodiche audio e latenza fuori dal ciclo video.

## 0.2.40

- Inferenza ONNX isolata con timeout, recupero progressivo e controllo per telecamera.
- Diagnostica ogni minuto in /data/ai-health.jsonl, con rotazione a 8 MiB.
- Scansione audio e inventario archivio in background, buffer web limitato, apertura HLS parallela.
- Il controllo di durata richiede almeno 24 ore consecutive di campioni dopo l'installazione.

# Novità

## 0.2.39

- Avviso di rilevamento nel pannello web alleggerito: niente download/decodifica della foto né animazione sopra al live; la notifica resta visibile e il tocco apre la camera.

## 0.2.38

- Registrazioni nel pannello web: niente più lampo nero ogni 30 s al passaggio da uno spezzone al successivo (resta l'ultimo fotogramma finché parte il file nuovo), a qualunque velocità.

## 0.2.37

- AI: una persona evidente che si muove apre l'evento già alla prima analisi (la persona vicina che passa in 2 secondi davanti alla camera non viene più persa).
- AI: la camera con un possibile oggetto da confermare viene analizzata per prima; la seconda conferma può arrivare fino a 6 s dopo l'ultima vista (prima 4 s dall'inizio), utile con molte camere sullo stesso mini PC.
- AI: una persona non viene più "assorbita" da un evento veicolo in corso; auto/moto/bici sovrapposte a una persona (tipico di notte all'infrarosso) non creano eventi veicolo; ogni veicolo ha un secondo sguardo ingrandito prima dell'evento e se è una persona diventa evento persona.
- AI: un cambio di quasi tutta l'immagine (persona proprio davanti, infrarosso) fa guardare più spesso per 2 s. Consumo invariato: stesso modello, stesse analisi.
- Sirena: se nella camera il suono dell'allarme è "silenzioso" (lampeggiava soltanto) viene portato a "intenso" per la durata dell'allarme e poi rimesso com'era.
- PTZ: avvio e stop della stessa camera in fila, nel registratore e nel pannello web: con un tocco breve la camera non gira più per 25 s.

## 0.2.36

- Nella schermata Registrazioni di HA/web compare l'elenco dei singoli eventi AI: toccandone uno si apre il filmato circa 5 secondi prima del rilevamento.

## 0.2.35

- I marker colorati della timeline registrazioni nella dashboard HA/web sono cliccabili e aprono direttamente l'orario del rilevamento.
- La riproduzione web precarica il clip successivo per ridurre il nero durante il passaggio tra segmenti.

## 0.2.34

- Corretto il live alternativo per Echo Show: il relay ora invia un MJPEG multipart valido, evitando il riquadro grigio quando una telecamera non accetta il decoder MSE.
- Durante la riconnessione resta visibile l'ultima snapshot invece di lasciare il riquadro vuoto.

## 0.2.33

- Aggiunta dashboard web EAC Vision diretta nella rete locale su porta 8099, protetta dal codice delle app e senza passare dall'interfaccia di Home Assistant.
- Nelle registrazioni è possibile inserire l'orario preciso fino ai secondi.

## 0.2.32

- Corretto il live web su Echo Show: il refresh delle snapshot non interrompe più i fallback MJPEG dopo 30 secondi e il retry riparte davvero quando il flusso si chiude.

## 0.2.31

- Nella vista web locale di Home Assistant, se l’Echo Show non accetta il decoder MSE di un riquadro, quel riquadro passa automaticamente al live MJPEG invece di restare su una snapshot.

## 0.2.30

- Riconosciuta correttamente la camera `CANCELLO GRANDE` anche quando Home Assistant aggiunge il suffisso del profilo (`mainStream`): torna sempre nel riquadro grande della vista principale.

## 0.2.29

- “CANCELLO GRANDE” viene usata come camera grande nella vista principale su tutti i dispositivi.

## 0.2.28

- Live multi-dispositivo più robusto: ogni riquadro riconnette il proprio flusso se WebSocket o decodifica si fermano.
- Watchdog del relay e profilo secondario leggero nella griglia per Echo Show, tablet, TV e più client contemporanei.

## 0.2.27

- La vista 7+1 ora lascia vuoto il riquadro in basso a destra con sette camere e lo riempie automaticamente quando viene aggiunta l’ottava.

## 0.2.26

- Vista principale reale 7+1: una camera grande, sei miniature e il riquadro vuoto in basso a destra; l’ottava camera lo riempie automaticamente.
- Zoom della camera singola con trascinamento mouse/touch, pinch a due dita, rotella e doppio tocco; il movimento resta nei bordi dell’immagine.

## 0.2.25

- Interfaccia web aggiornata: vista 7+1 live con sette telecamere, anteprime eventi compatte, zoom nella camera singola e riconnessione automatica del live.
- Registrazioni web più compatibili: riproduzione con ripiego automatico H.264 per i file HEVC/H.265.

## 0.2.24

- Conservazione configurabile fino a 365 giorni e stato storage condiviso con tutti i visori.
- Protezione dei giorni disponibile via LAN: i giorni protetti non vengono cancellati dalla pulizia automatica.

## 0.2.23

- Vista NVR L7 predefinita con sette telecamere.
- Rilevamento persone più affidabile per soggetti piccoli o lontani.
- Pannello AI aggiornato per l'analisi fino a 16 telecamere.

## 0.2.22

- Corretto l'avvio del processo FFmpeg del ripiego MJPEG nel relay del registratore.

## 0.2.21

- Corretto il percorso RTSP del ripiego MJPEG: il relay ora richiede esplicitamente la traccia video, come il decoder AI.

## 0.2.20

- Il ripiego MJPEG usa FFmpeg locale sul relay RTSP e viene aperto solo dalla telecamera che non passa il decoder nativo della TV.

## 0.2.19

- Il live per TV usa il flusso originale per le telecamere compatibili e la conversione MJPEG solo come ripiego per i decoder che non accettano il codec originale.
- La griglia Fire TV mantiene le immagini intere e senza etichette tecniche nel riquadro.

## 0.2.15

- **PTZ delle telecamere EZVIZ di nuovo fluido.** Home Assistant ora rinnova la sessione dell'account EZVIZ con un
  token: il registratore usava la sessione salvata, ormai scaduta, e il cloud rispondeva "non autorizzato". Con il
  token di rinnovo se ne ottiene una nuova (come fa l'integrazione a ogni avvio): tenendo premuto la telecamera si
  muove e si ferma al rilascio. Se il cloud non la raggiunge restano i pulsanti di Home Assistant, un passo per pressione.
- Le app possono spostare le telecamere nella vista condivisa (dalla Fire TV: OK tenuto premuto su una telecamera →
  Sposta): l'ordine nuovo arriva a tutti i dispositivi collegati.

## 0.2.14

- **Audio e video in tempo nelle registrazioni.** Le telecamere consegnano i pacchetti a singhiozzo (fotogrammi a
  gruppi, il fotogramma-chiave fino a 180 ms in ritardo) e il registratore li salvava con l'orario di arrivo: il
  video tremava e l'audio non corrispondeva alle immagini. Ora i tempi seguono il ritmo regolare della ripresa, con
  la stessa risposta per audio e video, e quando mancano dei pacchetti il tempo salta di un numero esatto di passi.
- Le registrazioni salvate dalle versioni 0.2.12 e 0.2.13 con lo stesso difetto vengono regolarizzate quando le
  apri, senza ricodificare il video.
- **Orario delle registrazioni giusto da solo:** le registrazioni nuove tengono conto del secondo che passa fra la
  ripresa e l'arrivo sul registratore. "Correzione orario registrazioni vecchie" serve solo per i file registrati
  fino al 10 dicembre 2026 e sparisce dalle impostazioni quando non ce ne sono più.
- **Telecamera offline:** se una telecamera è staccata le app mostrano "Telecamera offline" al posto di un errore.
  L'AI non perde tempo, né un posto tra le telecamere analizzate, con le telecamere staccate: quando si ricollegano
  riparte da sola.
- Il pannello è più fermo: la scheda di una telecamera staccata non lampeggia più fra errore e ripresa.

## 0.2.13

- Vista condivisa a sette telecamere con CANCELLO GRANDE in evidenza e riquadri interi.
- Spostamento delle telecamere con le frecce del telecomando Fire TV nella modalità Sposta.
- Posizioni della vista salvate per i dispositivi collegati.

## 0.2.12

- Riparate le registrazioni con un salto nei timestamp dopo il primo fotogramma: i file già
  salvati tornano riproducibili su iPhone, PC e altri client senza ricodificare il video.
- Le nuove registrazioni usano l'orologio del registratore per i timestamp in ingresso, così
  un salto dell'orologio RTSP non può lasciare il video fermo mentre il lettore avanza.
- La correzione dei timestamp si applica anche prima della conversione H.264 richiesta da alcuni
  dispositivi. I file originali restano intatti: viene preparata una copia su richiesta.

## 0.2.11

- Riparazione audio più prudente: le EZVIZ azzerano l'audio quando c'è silenzio, quindi la
  telecamera viene riavviata solo se non arriva nessun suono per 8 ore di fila (max 1 volta al giorno).

## 0.2.10

- **Audio riparato da solo.** Ogni 10 minuti il registratore ascolta ogni telecamera: se una manda
  solo silenzio digitale per mezz'ora (capita con le EZVIZ H8c appena accese), accende il microfono
  EZVIZ se era spento e riavvia la telecamera, al massimo una volta ogni 12 ore. Un posto
  silenzioso di notte non conta come guasto.

## 0.2.9

- Impostazioni telecamera più pulite: nascosti tergicristallo, autofocus e data/ora che ONVIF crea anche
  per le telecamere che non li hanno; "Riavvia la telecamera" sempre disponibile (utile se una
  telecamera nuova manda audio muto: dopo il riavvio l'audio torna).

## 0.2.8

- **PTZ senza ritardo.** Con l'account EZVIZ di Home Assistant la telecamera parte quando premi
  e si ferma appena lasci (prima faceva un passo alla volta e continuava dopo il rilascio).
- Diagnostica per l'assistenza (flussi audio delle telecamere).

## 0.2.7

- **Comandi della telecamera anche nel pannello web.** Aprendo una telecamera dal pannello
  EAC Vision di Home Assistant ci sono i tasti PTZ (frecce da tenere premute), Faretto, Sirena
  e Impostazioni (tutte le opzioni EZVIZ/ONVIF: segui il movimento, luce di stato...).

## 0.2.6

- **Comandi delle telecamere nelle app (EZVIZ e ONVIF tramite Home Assistant).** Se in
  Home Assistant c'è l'integrazione EZVIZ, le app mostrano i tasti Sirena, Faretto e PTZ
  della telecamera. Ogni telecamera ha anche la pagina Impostazioni con tutti gli interruttori,
  selettori e numeri di Home Assistant (segui il movimento, luce di stato, infrarossi, privacy,
  modalità allarme...). Il dispositivo EZVIZ viene abbinato da solo (dispositivo, MAC, numero
  di serie o nome); se serve si sceglie a mano nella scheda della telecamera.
- **Parla.** Se la telecamera accetta l'audio di ritorno (ONVIF backchannel), le app
  inviano il messaggio vocale registrato tenendo premuto il tasto.

## 0.2.5

- **Fire TV: Sottotenda (EZVIZ "2560x1440") sempre dal vivo.** A volte il primo pezzo
  di video non porta ancora la misura vera: ora il server aspetta i pezzi successivi
  (o usa la misura gia nota) prima di mandare la correzione, invece di mandare
  2560x1440 che la Fire TV Stick rifiuta.

## 0.2.4

- **Griglie da 6 o più camere su TV e Fire TV.** Le app possono chiedere il profilo
  ONVIF leggero di ogni camera, quello che usa già l'AI. Con più di 4 riquadri la
  griglia lo usa da sola, così TV LG e Fire TV mostrano 6 camere dal vivo. Fino a 4
  riquadri resta il video HD.

## 0.2.3

- **Fire TV e PC: video dal vivo anche per le camere EZVIZ "2560x1440".** La stessa
  correzione della 0.2.2 vale ora anche per la diretta usata da Fire TV, TV e PC:
  la camera che dichiara 2560x1440 ma manda 1920x1080 non viene più scambiata per
  un video troppo pesante.

## 0.2.2

- **iPhone: niente più riquadro verde.** Alcune camere EZVIZ dichiarano un video
  2560x1440 ma mandano immagini 1920x1080: l'iPhone riempiva di verde lo spazio
  mancante. Ora il server legge la misura vera dal video e la comunica all'iPhone.
- Il registro non mostra più errori quando un'app chiude la diretta prima che
  parta.

## 0.2.1

Le persone lontane non sfuggono più.

- **Movimenti piccoli e lontani.** Un secondo controllo del movimento, più fine e
  senza sfocatura, vede anche chi passa lontano (per esempio fuori dal cancello,
  dietro le sbarre). Appena c'è un piccolo cambiamento, la camera viene analizzata
  ogni 0,7 s invece di aspettare il controllo lento.
- **Zoom sulla zona del movimento.** Se il movimento è piccolo e in un punto
  preciso, l'AI ingrandisce quella zona prima di analizzarla: una persona di pochi
  pixel diventa grande abbastanza da essere riconosciuta. Ogni 1,5 / 2,5 / 4 s
  resta comunque l'analisi dell'immagine intera.
- **Scena ferma solo quando è davvero ferma.** Il controllo ogni 10 s parte solo
  dopo 3 s senza nessun cambiamento, anche piccolo.
- **Più core per l'AI.** Il modello usa tutti i core del mini PC tranne uno (prima
  la metà), così ogni analisi è più veloce.

## 0.2.0

AI più leggera, stesso rilevamento.

- **Decodifica sulla GPU del mini PC.** Se il mini PC ha una grafica Intel o AMD
  (VA-API), il video per l'AI si decodifica sulla GPU invece che sulla CPU. Se la
  GPU non riesce, la telecamera passa subito alla CPU da sola. Il riquadro di ogni
  camera mostra quale decodifica sta usando.
- **Niente analisi inutili a scena ferma.** Quando nell'immagine non cambia
  niente, l'AI fa solo un controllo di sicurezza ogni 10 secondi. Basta un piccolo
  cambiamento, anche una persona lontana, per tornare al controllo normale
  (1,5 / 2,5 / 4 s) e all'analisi rapida durante il movimento. Nelle prove su una
  scena ferma le analisi in 10 minuti sono scese da 359 a 58.
- **Secondo sguardo, come sul registratore PC.** Prima di aprire un evento su un
  oggetto piccolo o lontano, l'AI lo riguarda ingrandito. Se da vicino non è
  niente di convincente, l'evento non parte. Se era un'altra cosa (un gatto, non
  una persona), l'evento è del tipo giusto.
- **Un solo evento per oggetto.** Un rilevamento di un altro tipo sopra un evento
  già in corso (il cane che per un attimo sembra una persona) conta come
  quell'evento.
- **Auto parcheggiate ignorate.** Un veicolo fermo nello stesso punto da più di
  20 secondi non apre eventi, anche se gli passa qualcosa vicino. Le persone
  invece fanno sempre scattare l'evento.
- Il controllo del movimento leviga il rumore del sensore (notte, compressione),
  quindi a riposo scatta meno spesso senza motivo.
- Il pannello si aggiorna solo quando qualcosa cambia davvero, al massimo ogni
  2 secondi per i contatori. Gli eventi si rileggono dal disco solo quando ce ne
  sono di nuovi.
- Anche il recupero degli eventi dalle registrazioni usa la GPU e il secondo
  sguardo.
- Pannello con lo stile EAC: stessi colori, caratteri (Sora e Inter, inclusi
  nell'app) e pulsanti del sito eactechnologies.it.
- Se il servizio non risponde, l'avviso mostra un messaggio breve invece del
  codice della pagina di errore.

## 0.1.38

- Il decoder AI invia 3 invece di 5 fotogrammi al secondo per telecamera.
  Il controllo periodico ogni 1,5 secondi e l'analisi rapida durante il
  movimento restano attivi; diminuiscono i fotogrammi elaborati solo per
  calcolare il movimento. L'effetto sul carico CPU dipende dal flusso video.
- Nelle impostazioni AI ogni camera può scegliere la frequenza del controllo
  senza movimento: Rapido (1,5 s), Bilanciato (2,5 s) o Risparmio (4 s).
  Il valore predefinito resta Rapido, così non si perde la frequenza attuale.

## 0.1.37

- Ogni telecamera AI viene controllata periodicamente anche quando il movimento
  occupa una parte troppo piccola dell'immagine per attivare il filtro rapido.
  In presenza di movimento resta il controllo più frequente.
- Le analisi periodiche richiedono lo spostamento del soggetto prima di creare
  un evento, per ridurre i falsi allarmi su oggetti fermi.

## 0.1.36

- Recupero storico selettivo per una sola telecamera, con checkpoint separato:
  permette di riesaminare Entrata senza usare CPU per le altre camere.

## 0.1.35

- Scelta di 6 telecamere analizzate insieme nelle impostazioni AI. La disattivazione
  di «Rileva» resta disponibile per ogni telecamera e non ferma la registrazione H24.

## 0.1.34

- Scelta di 5 camere per il rilevamento AI; ogni camera può disattivare «Rileva»
  senza interrompere la registrazione continua.
- Protezione dei filmati per telecamera e giorno dalla pulizia automatica per
  età o spazio, con pulsante in Registrazioni e elenco in Impostazioni → Archivio.

## 0.1.29

- Il proxy HLS riprova automaticamente un segmento quando go2rtc restituisce
  un errore temporaneo all'avvio. Riduce i video neri e i blocchi nell'app iPhone.

## 0.1.28

- Dopo un riavvio, la scansione approfondita delle ore serali riprende dal
  checkpoint e termina prima della scansione generale del giorno.

## 0.1.27

- Un veicolo fermo non genera un evento solo perché si muove qualcosa in un'altra
  parte dell'immagine. Per i veicoli in diretta serve movimento nella loro zona;
  persone e animali mantengono la sensibilità precedente.

## 0.1.26

- L'app iPhone può leggere e salvare le impostazioni AI generali e quelle di ogni
  telecamera con la password per le app.
- Il live iPhone può richiedere il profilo ONVIF leggero se il flusso principale
  si blocca; non cambia la qualità del video registrato.
- Il recupero storico può ripassare una fascia oraria a 5 fotogrammi al secondo
  ed esaminare anche immagini ferme a intervalli regolari, per cercare eventi
  brevi mancati dalla prima scansione. Non invia nuove notifiche per il passato.

## 0.1.25

- Se il profilo ONVIF principale di una camera non contiene audio ma il profilo
  leggero dell'AI lo offre, le nuove registrazioni prendono il video principale
  e l'audio dal profilo leggero. Il video resta copiato senza ricodifica.
- Se il profilo audio secondario si interrompe, la registrazione video torna al
  profilo principale e riprova l'audio più tardi.

## 0.1.24

- Il recupero dei rilevamenti già avviato riprende automaticamente dal punto salvato
  dopo un riavvio dell'add-on. La scansione continua a bassa priorità senza inviare
  notifiche per gli eventi storici.

## 0.1.23

- Il recupero dei rilevamenti inserisce una pausa fra le clip, lasciando capacità CPU
  alle registrazioni e al rilevamento in diretta sul mini PC.

## 0.1.22

- Il recupero degli eventi usa l'elenco delle telecamere salvate anche quando gira come processo
  separato dall'interfaccia, così analizza davvero tutte le registrazioni selezionate.

## 0.1.21

- Gli eventi recuperati dalle registrazioni H24 compaiono subito nella schermata Eventi, senza
  riavviare il registratore. Incluso uno strumento di recupero per un giorno specifico: lavora
  su una sola telecamera alla volta, riprende dopo un'interruzione, evita i duplicati e non
  manda notifiche retroattive.

## 0.1.20

- Rilevamento AI più sensibile ai passaggi brevi e alle persone lente: eliminato un secondo filtro
  di movimento che scartava una persona già riconosciuta. Gli eventi sono salvati appena rilevati
  e un errore nel salvataggio non ferma più l'analisi delle altre telecamere.
- Le registrazioni nuove usano le opzioni del contenitore MP4 dentro il segmentatore FFmpeg:
  indice all'inizio del file e nessuna lista di modifica audio errata. Le clip vecchie con audio
  non riproducibile vengono riparate a richiesta senza ricodificare il video.
- La conversione H.264 a richiesta usa un numero limitato di thread, così la visione delle
  registrazioni pesa meno sull'analisi AI.

## 0.1.19

- La conversione H.264 delle registrazioni vecchie (che non hanno l'indice all'inizio del file)
  ora riprova con un metodo di scorta e, se fallisce, scrive nel registro dell'add-on l'errore
  esatto di ffmpeg: cosi si vede subito il motivo riga per riga.

## 0.1.18

- Le registrazioni si possono vedere anche sui dispositivi che non decodificano il codec
  della telecamera (di solito H.265): le app chiedono al registratore la versione convertita
  in H.264 (480p) con il parametro conv, che viene preparata a richiesta e tenuta in cache.

## 0.1.17

- Corretta l'etichetta della versione mostrata alle app e alla pagina web (riportava 0.1.15).
- Spiegazione piu chiara della impostazione "Latenza camere" nella pagina web: a cosa serve,
  come regolarla confrontando l'orario dell'app con l'orologio a schermo della telecamera,
  e cosa non cambia (rilevamento AI, eventi, live).

## 0.1.16

- Nuova impostazione «Latenza camere (secondi)» nella pagina Impostazioni → Rilevamento AI: le app mostrano nelle registrazioni l'orario vero dei fotogrammi (quello dell'orologio a schermo della telecamera) e gli eventi si aprono nel punto giusto. Utile quando l'orario dell'app risulta di 5–15 secondi avanti rispetto alla telecamera.
- Le registrazioni hanno l'indice MP4 all'inizio del file (faststart): la riproduzione su Android parte subito.
- Nella pagina web un avviso in basso a destra segnala i nuovi rilevamenti con la foto; lo tocchi e si apre il live della telecamera. Si attiva e disattiva nelle Impostazioni di riproduzione.

## 0.1.15

- La vista Telecamere permette di riordinare le camere con trascinamento su PC oppure toccando camera e posizione. L'ordine resta salvato e viene restituito anche alle app collegate.

## 0.1.14

- I picchi audio nella timeline di Home Assistant sono rosa, distinti dagli eventi persona arancioni.
- I file HEVC marcati `hev1` vengono preparati su richiesta come `hvc1` per il lettore iPhone. Anche le registrazioni già esistenti restano disponibili; il video viene copiato senza ricodifica e la copia temporanea ha un limite di 256 MB.

## 0.1.13

- Le notifiche Companion degli eventi AI includono il collegamento al live della telecamera nell'app iPhone EAC Vision 1.2.3.
- La barra delle registrazioni mostra i picchi audio nei blocchi di cinque minuti. L'indice usa solo l'audio dei file MP4 già chiusi, un file alla volta; non analizza il video. I risultati si popolano gradualmente e restano locali all'add-on.

## 0.1.11

- Alleggerito il controllo dell'archivio per i segmenti brevi: il conteggio dello spazio usa la pulizia periodica e legge i dati di ogni file una sola volta. Lo stato audio viene aggiornato ogni cinque minuti, evitando scansioni frequenti del NAS.

## 0.1.10

- I segmenti MP4 vengono chiusi ogni 30 secondi, così un evento recente compare nelle registrazioni molto prima rispetto ai precedenti 5 minuti. La durata effettiva dipende dai fotogrammi chiave della camera.
- Il pulsante «Registrazione» di un evento aspetta il segmento corretto e lo apre automaticamente quando è pronto, senza riprodurre un video precedente.
- Impostazioni e client NVR indicano se i file registrati contengono una traccia audio. Quando manca, occorre abilitare l'audio nel profilo ONVIF della telecamera.

## 0.1.9

- La scelta del video leggero per l'AI prova anche i profili ONVIF con nomi generici come `profile_2`, verificandone la risoluzione prima di usarli. Questo aiuta le telecamere che non chiamano il flusso secondario `subStream`.
- Live e registrazioni H24 continuano sul profilo principale; se un profilo AI non si apre o è troppo piccolo, resta attivo quello principale.

## 0.1.8

- Quando la camera offre un profilo ONVIF secondario compatibile, l'AI lo usa per ridurre il lavoro di decodifica; il live e le registrazioni H24 restano sul flusso principale.
- Il profilo leggero viene provato prima dell'uso. Se si interrompe o se la registrazione segnala un errore, l'analisi torna automaticamente al flusso principale.
- Meno copie di fotogrammi quando non c'è movimento e un solo thread OpenCV per limitare i picchi di CPU.

## 0.1.7

- Il lettore AI richiede solo la traccia video al relay e usa un singolo thread anche per l'uscita FFmpeg; eliminato un timeout I/O ridondante che poteva chiudere il flusso.
- Se il decoder si chiude prima del primo fotogramma, Impostazioni AI mostra il motivo restituito da FFmpeg, nascondendo eventuali URL e credenziali della telecamera.
- Il controllo automatico include un flusso RTSP sintetico attraverso go2rtc e FFmpeg, oltre al video campione con persone.

## 0.1.3

- La barra giornaliera delle registrazioni mostra dove l'AI ha rilevato persone (arancione), animali (verde) e veicoli (viola).
- L'API degli eventi accetta `day=AAAA-MM-GG` e legge gli eventi archiviati di quel giorno, anche se non sono più tra gli ultimi 500 in memoria. Le app possono mostrare gli stessi segni colorati.

## 0.1.2

- Analisi AI a 5 fotogrammi al secondo, con nuove analisi fino a tre volte al secondo durante il movimento: un passaggio breve può essere confermato in due fotogrammi come nella versione PC.
- Il movimento resta attivo per tre secondi dopo l'ultimo cambiamento; soglia regolata dalla sensibilità della telecamera e filtro per i cambi di luce estesi.
- «Analisi attiva» compare solo dopo il primo fotogramma ricevuto. Ogni camera mostra fotogrammi e analisi elaborati, eventuale video fermo e se è esclusa dal limite delle camere AI.

## 0.1.1

- Aggiunto il flusso HLS/TS come alternativa al formato fMP4 per i client iPhone con camere H.264.

## 0.1.0

- Prima edizione AI per mini PC amd64: stessa dashboard e registratore dell'edizione HA senza AI.
- Modello YOLOX Tiny della versione PC, inferenza CPU ONNX Runtime, rilevamento persone, veicoli e animali con filtro del movimento.
- Impostazioni AI per telecamera, eventi con istantanee e API per i client EAC Vision.
- Archivio con pulizia automatica, codice client personalizzabile, stato di CPU/memoria/disco e nomi delle camere nascondibili nel live.
- Anteprima del video durante il trascinamento della timeline delle registrazioni.
- Live HLS/fMP4 protetto dal codice client per il lettore iPhone.
