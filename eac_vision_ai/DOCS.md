# EAC Vision AI Home Assistant

Edizione per **mini PC amd64**. Importa le camere dall'integrazione ONVIF di Home Assistant, mostra il live e registra H24 su disco o NAS montato sotto `/media`. La dashboard mantiene il fotogramma intero; clicca una camera per audio, schermo intero e registrazioni. Nella scheda **Eventi AI** trovi persone, veicoli e animali rilevati con istantanea e collegamento al video di quell'ora.

Nelle **Impostazioni → Rilevamento AI** puoi attivare/disattivare l'analisi, scegliere quante telecamere analizzare contemporaneamente (inizialmente 4), regolare sensibilità e categorie per ogni camera. L'AI usa il modello YOLOX Tiny della versione PC: il video si decodifica sulla GPU del mini PC quando possibile, il modello gira sulla CPU e analizza spesso solo quando c'è movimento. Gli oggetti lontani vengono riguardati ingranditi prima di creare un evento, come sul registratore PC. Prova prima con una camera sul tuo mini PC e controlla CPU, memoria e temperatura prima di aumentare il numero.

Se una telecamera è staccata (spenta o senza rete) le app collegate mostrano **Telecamera offline** invece di un errore e l'AI non la analizza finché non torna: non occupa un posto fra le telecamere analizzate. Il pannello mostra la sua scheda spenta, senza errori che lampeggiano.

Per l'archivio scegli una cartella già esistente sotto `/media`. Le nuove installazioni conservano 3 giorni di video e verificano ogni 5 minuti i file più vecchi. Il limite GB è facoltativo; l'app cerca comunque di riservare almeno il 5% del disco (minimo 2 GB) e non usa più dell'80% della capacità totale per le proprie registrazioni. Il segmento ancora in scrittura non viene cancellato.

Nelle impostazioni trovi anche uso di CPU/memoria del servizio, spazio usato dai video, codice per collegare PC/TV/telefono modificabile e interruttore per togliere i nomi delle camere dalla griglia live. Se cambi il codice, aggiornalo nei client già collegati.

Per usare i client fuori casa con Tailscale, installa Tailscale sia sul mini PC HA sia sul dispositivo da cui guardi; inserisci nell'app l'IP Tailscale `100.x.y.z` del mini PC, porta 8767 e il codice client. Nella rete locale puoi anche aprire la dashboard web direttamente su `http://IP_DI_HOME_ASSISTANT:8099`: inserisci lo stesso codice delle app e si apre EAC Vision senza passare dal pannello HA. DuckDNS da solo apre Home Assistant ma non inoltra l'API NVR: serve un proxy HTTPS che inoltri `/eacnvr/` e i WebSocket. Non pubblicare le porte 8099/8767 direttamente su Internet.

Questa edizione è separata da quella senza AI per Raspberry Pi. Le due app hanno dati di configurazione separati. Evita di registrare le stesse camere con entrambe sullo stesso Home Assistant.

## Zona di rilevamento AI

In Impostazioni, nella scheda della telecamera sotto Rilevamento AI, premi **Disegna zona** e tocca i vertici in ordine (da 3 a 32), poi Chiudi forma. Trascina un vertice per correggerlo, un lato per aggiungere un punto o l’interno per spostare la zona. Includi il pavimento davanti alla porta. Il punto usato è il centro del bordo inferiore del riquadro del soggetto. Premi **Salva zona**. Verifica la zona se muovi una PTZ.

L'interruttore generale **Solo zone AI** vale per tutti i dispositivi. Quando è attivo limita gli eventi e gli avvisi di EAC Vision AI alle aree salvate. Le telecamere senza zona continuano a rilevare sull’intera immagine. Quando è spento rimangono i disegni e si rileva ovunque. Le registrazioni continuano a inquadrare tutta la scena.

Per le automazioni usa l’aiutante **EAC Vision Solo zone AI** (input_boolean.eac_vision_solo_zone_ai) con le azioni input_boolean.turn_on e input_boolean.turn_off. Il componente lo crea al primo avvio. Il pannello segnala se il collegamento è disponibile.

## Sensori per automazioni

In Home Assistant seleziona un trigger Stato e cerca EAC Vision seguito dal nome della telecamera. Ogni telecamera ha i sensori binari Rilevamento (qualsiasi categoria), Persona, Animale e Veicolo. Per reagire a una presenza nuova scegli da off a on. Il sensore resta attivo durante l’evento e torna spento dopo circa 8 secondi senza conferme. Se l’analisi è ferma diventa non disponibile. Gli ID sono binary_sensor.eac_vision_CAMID_persona e analoghi. Sono stati virtuali pubblicati dal server tramite API e ripristinati dopo il riavvio di HA. Per un trigger per evento si può usare anche eac_vision_ai con camera_id e label.
