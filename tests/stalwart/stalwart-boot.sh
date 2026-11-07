#!/bin/bash
# Stalwart v1.0.1 für tests/stalwart/run.sh: Phase A im Recovery-Modus
# (Domain, Listener, Konten), danach normaler Betrieb im Vordergrund.
cd /scratch/st || exit 1
export STALWART_RECOVERY_ADMIN=havora:Test-Recovery-1234567890
U="http://127.0.0.1:18080/jmap/"; H='Content-Type: application/json'
B='{"using":["urn:ietf:params:jmap:core","urn:stalwart:jmap","urn:ietf:params:jmap:principals"],"methodCalls":['
JR() { curl -s -u "$STALWART_RECOVERY_ADMIN" -H "$H" "$U" -d "$B$1]}"; echo; }
wait_up() { for _ in $(seq 1 60); do curl -s -o /dev/null http://127.0.0.1:18080/jmap/session && return; sleep 1; done; }
echo '{"@type": "RocksDb", "path": "/scratch/st/data"}' > config.json
STALWART_RECOVERY_MODE=1 STALWART_RECOVERY_MODE_PORT=18080 STALWART_RECOVERY_MODE_LOG_LEVEL=warn stalwart --config config.json > logA.txt 2>&1 &
wait_up; sleep 1
JR '["x:Domain/set",{"create":{"d":{"name":"muster.de"}}},"0"]' | cut -c1-200
D=$(JR '["x:Domain/get",{"ids":null,"properties":["name"]},"0"]' | sed -n 's/.*"id":"\([^"]*\)".*/\1/p' | head -1)
JR '["x:SystemSettings/set",{"update":{"singleton":{"defaultDomainId":"'"$D"'","defaultHostname":"mail.muster.de"}}},"0"]' | cut -c1-200
JR '["x:Account/set",{"create":{"u1":{"@type":"User","name":"alice","domainId":"'"$D"'"},"u2":{"@type":"User","name":"bob","domainId":"'"$D"'"},"u3":{"@type":"User","name":"admin","domainId":"'"$D"'"}}},"0"]' | cut -c1-300
JR '["x:NetworkListener/set",{"create":{
 "h":{"name":"http","bind":{"127.0.0.1:18080":true},"protocol":"http","useTls":false,"implicitTls":false},
 "s":{"name":"smtp","bind":{"127.0.0.1:2525":true},"protocol":"smtp","useTls":true,"implicitTls":false},
 "m":{"name":"submission","bind":{"127.0.0.1:4587":true},"protocol":"smtp","useTls":true,"implicitTls":false},
 "t":{"name":"submissions","bind":{"127.0.0.1:4465":true},"protocol":"smtp","useTls":true,"implicitTls":true}}},"0"]' | cut -c1-300
kill %1; wait
echo "### Phase B"
touch /scratch/st/ready-b
exec stalwart --config config.json
