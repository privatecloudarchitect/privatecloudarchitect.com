# The key residue read, for a minion whose key pair was generated on the master and seeded at first boot: where else on
# this guest a copy of the private key is left. It reads only, and nothing on the guest changes. The line it searches
# for is taken from the minion's own minion.pem inside the command, when the command runs, so no part of the key is in
# this file, in the rendered state, in the job's return or in the master's job cache: the return is file paths only.
# A path in the return means that file holds the key's text. The key directory itself is left out of the search.
{% set pki_dir = salt['config.get']('pki_dir') %}
{% if grains['os_family'] == 'Windows' %}

# Windows: the fifth line of minion.pem, searched in the places Windows Setup, Sysprep, VMware's customization and a
# first logon write to, and in the setup and run-once registry keys.
guestcfg-key-residue-scan:
  cmd.run:
    - shell: powershell
    - name: >-
        $ErrorActionPreference='SilentlyContinue';
        $line=(Get-Content -LiteralPath '{{ pki_dir }}\minion.pem')[4].Trim();
        if(-not $line){ 'residue-unread'; exit 0 };
        $roots='C:\Windows\Panther','C:\Windows\System32\Sysprep','C:\Windows\Temp','C:\Windows\Setup','C:\sysprep','C:\Users','C:\ProgramData','C:\Windows\Logs','C:\Windows\debug','C:\Windows\System32\LogFiles';
        foreach($r in $roots){ if(Test-Path -LiteralPath $r){ Get-ChildItem -LiteralPath $r -Recurse -File -Force |
        Where-Object { $_.Length -lt 64MB -and $_.FullName -notlike '*\conf\pki\minion\*' } |
        Select-String -SimpleMatch -Pattern $line -List | ForEach-Object { 'file ' + $_.Path } } };
        foreach($k in 'HKLM:\SYSTEM\Setup','HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\RunOnce','HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Run'){
        Get-ChildItem -Path $k -Recurse | ForEach-Object { $key=$_; foreach($n in $key.GetValueNames()){
        if([string]$key.GetValue($n) -like ('*' + $line + '*')){ 'registry ' + $key.Name + ' ' + $n } } } };
        'residue-scan-done'
{% else %}

# Linux: the fifth line of minion.pem as text, and a stretch of the whole file as one line of base64, the form the
# user-data carries it in, searched where cloud-init, the install and the logs write.
guestcfg-key-residue-scan:
  cmd.run:
    - name: >-
        k='{{ pki_dir }}/minion.pem';
        line=$(sed -n 5p "$k" | tr -d '\r');
        b64=$(base64 -w0 "$k" | cut -c121-180);
        if [ -z "$line" ] || [ -z "$b64" ]; then echo residue-unread; exit 0; fi;
        for pat in "$line" "$b64"; do
        grep -rlsF -e "$pat" /var/lib/cloud /run/cloud-init /var/log /var/cache /opt /tmp /var/tmp /root /home /etc 2>/dev/null;
        done | grep -v "^{{ pki_dir }}/" | sort -u | sed 's/^/file /';
        echo residue-scan-done
{% endif %}
