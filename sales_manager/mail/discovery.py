"""Read the domain's HTTPS mail configuration before opening either mail connection."""
import re
from itertools import product

import httpx
from defusedxml import ElementTree
from defusedxml.common import DefusedXmlException

from sales_manager.core.contacts import ascii_domain


class ConfigurationUnavailable(ValueError):
    pass


def microsoft_hosts(imap, smtp):
    return imap == 'outlook.office365.com' and smtp in (
        'smtp.office365.com', 'smtp-mail.outlook.com', 'outlook.office365.com')


def endpoints(xml, domain):
    root = ElementTree.fromstring(xml)
    for provider in root.findall('emailProvider'):
        if domain not in {ascii_domain(x.text or '').lower() for x in provider.findall('domain')}:
            continue
        def servers(tag, protocol, secure):
            for server in provider.findall(tag):
                if server.get('type') != protocol:
                    continue
                host = (server.findtext('hostname') or '').strip().lower().replace('%emaildomain%', domain)
                if not re.fullmatch(r'(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z0-9-]+', host):
                    continue
                port = server.findtext('port')
                if (server.findtext('socketType'), port) not in secure:
                    continue
                username = server.findtext('username')
                if username not in ('%EMAILADDRESS%', '%EMAILLOCALPART%'):
                    continue
                yield host, int(port), {a.text for a in server.findall('authentication')}, username
        incoming = servers('incomingServer', 'imap', {('SSL', '993'), ('STARTTLS', '143')})
        outgoing = servers('outgoingServer', 'smtp', {('SSL', '465'), ('STARTTLS', '587')})
        for (ih, ip, ia, iu), (sh, sp, sa, su) in product(incoming, outgoing):
            if microsoft_hosts(ih, sh):
                return 'ms_oauth', ih, ip, sh, sp
            if (ia & {'password-cleartext', 'plain'} and sa & {'password-cleartext', 'plain'}):
                account_type = 'auto'
                if iu == '%EMAILLOCALPART%':
                    account_type += '-imaplocal'
                if su == '%EMAILLOCALPART%':
                    account_type += '-smtplocal'
                return account_type, ih, ip, sh, sp
            if 'OAuth2' in ia and 'OAuth2' in sa:
                if (ih, sh) == ('imap.gmail.com', 'smtp.gmail.com'):
                    return 'google_oauth', ih, ip, sh, sp
                raise ValueError('Провайдер требует OAuth2. Для него нужна зарегистрированная почтовая интеграция.')
    return None


def discover(email, tls, cancel):
    domain = ascii_domain(email.rsplit('@', 1)[-1]).lower()
    if not re.fullmatch(r'(?:[a-z0-9-]+\.)+[a-z0-9-]+', domain):
        raise ValueError('Некорректный домен почты.')
    urls = (f'https://autoconfig.thunderbird.net/v1.1/{domain}',
            f'https://autoconfig.{domain}/mail/config-v1.1.xml',
            f'https://{domain}/.well-known/autoconfig/mail/config-v1.1.xml')
    with httpx.Client(verify=tls, timeout=4, follow_redirects=False, trust_env=False) as client:
        for url in urls:
            if cancel.is_set():
                raise RuntimeError('Подключение отменено.')
            try:
                with client.stream('GET', url) as response:
                    if response.status_code != 200:
                        continue
                    data = bytearray()
                    for chunk in response.iter_bytes(8192):
                        data.extend(chunk)
                        if len(data) > 65536 or cancel.is_set():
                            break
                    else:
                        settings = endpoints(bytes(data), domain)
                        if settings:
                            return (email, *settings)
            except (httpx.HTTPError, ElementTree.ParseError, DefusedXmlException):
                continue
    raise ConfigurationUnavailable('Настройки домена не найдены. Укажите серверы, опубликованные вашим провайдером.')
