"""First-run view defaults for VW_FillFast. Never creates or saves a material."""
import base64
import json
import os
import platform
import re
import time
from dataclasses import dataclass
from pathlib import Path
import cv2
import numpy as np
import main as core

VIEWS=("Basic Data 1","Basic Data 2","Classification","Extended SPP Basic Data",
       "MRP 1","MRP 2","MRP 3","MRP 4","Advanced Planning","Extended SPP",
       "Plant Stock","WM Execution","WM Packaging")
WANTED=frozenset((0,1,2,4,5,6,7,8))
NOTICE="Only required once per system for default setup."
# Templates are restricted to the selection dialog's labels and action button.
_IMAGES=['iVBORw0KGgoAAAANSUhEUgAAAIkAAAAUCAAAAACct0GIAAAHrklEQVRIDW3Be5CVZQEG8Od5v8s5u9y0i01Of1bWCCjLLpdd9gIIseweds+yLCqm2aQWY3IJFjhnd1GYUhhBxnIqrMhKRXZRbqKijdiUigXqOE5Zf+RlTEfLdPfsuXzf975PLDAZjb8fF0CEiLOE6FhsKhBFfBJhDAEIAHGWABBjRPyXAEKgCBFjRADC/yAA4bTxXIAjPiAIskm2dwcGBRGEAZOUK0wcTgnnpId9ep6ccB7SBTbyqso4Jx5fDEsT4sQHIRgkxYl+wasqIw596/DJuFBHjUgKslFn7w4MCgIB0MGjrAvoHM6gHxvfIfJwPq9YHYWigwiBAEwCJsbDGaJnDRycAueIcwTiYwIX6qgHAQSTqKN3B/ZBgADIGGsNPELCGZ4N1L9bN2zBeVRo7L616BnCQQQgwoPzHAjnAMMksArg2ShlYpwjEGeJgMSFOmoIiICrLMlt1z5Igoykmf8qEjg21cAZQFBiHl774oRq4QxnIEcDN1y/fKDQ2LXeAKCX8Dd5UzHByYsMBCvHy7MDXtzU1etUV/MLgAIBB4IY44wgsb1yOAQhAklpxepdo0OODmPo6ltznrdn0xee+VTR8xApSEo3lX994UhVEo8rV5flOwcg8qKmznzUkO0dP2LKE1zxpz98eKpnr7+hOQorvqJQ03rWhZXGbI6Vhq88IKewEARBLN8GpSobGY8WAFsm7A8AgUASLc7daYck4TQKsxfnDPD3JbN2J1WmHCRBOZrf2ic/sGWmSpMqKQ2nkPjBcHNHvjD7G6uqXSUZX3y7bdn290KERGX0MyZ2fqllwfbRSlPXxiAJTfJhGJJ+LANLGicvSVkHgh3DT/gACCApdq3dZYck4TQKs9tyjI23d8Mjl+HALa7q1EVXPpP4Xzw47x9elDr16fLsrgFTamlb7TV15JveGg106iIvDl5s39Fj6UeGenAD+afPT3nf+b5cEvonMvO/713W9s6TxTU5OjzXnSp+9fUDUwxIcUVh8xQDJwDuzz+4/p7ioOBAAMTMTE5VRfx10d2th3oP1W5+6sDE2swW6vhsH7n7X07XL1ubKjV2f882LumzDe35dEUM8VrbJQdSH9GNj/dtOjJ16/EjXm3H7ahM695astO782bWW9uWvpZ5dKp7ZfGPukvfOfZwLQEj7io+V/Rwztcm31UZFBwIgJjRkbOG8T+blm+av2izebNxy1WzO/sVV4/6fCWz7/L6TN4vzm3Na05H32hjx4Av67mg9NsbbcOBBCg3Z9Z6716xbV5z29ak0tCVp61ZlgvqsvkkbsxujL6lwdHq57NDtQaQ4XY+hRigQLH9sruGBwUCIIC6bC6ynv9m+4pvztm6HK7h5mxLdqOfLgytBnloypxMH4rzW/vsnM6+kZaOASdR8MsuPbguwQk13bHCfdTc2z2jfUtcaezK0db0bPBnZHNJZe7SVW93DlyZpJ/NDk3zARg+VvSLKYEQIGG3HZITAAKo68pFXuy/sOSeya3l0Dl995bmzgHYhnf2znpp6S9nNGT6WZrbmndzOvqKjR0DHuQgBsXq0dQLPde1L65SQt28dl77bUm5sSvPZHrPGn9mZ85Fze39Hyy66dpxpZeyQzU+APKgYgkQcZrv7S4OCmMIoK4rV5lU0P41fykuyF07OrFkULtgR/HVzoO15VeWPji9IdOH0rzF+UpLZ64wt2MgpgUT4xnQDjdN3da4I1Mla0sNbVtcuSGbM3Z696agLpu3UXPr1vfm5r8+6r2YHao1AMj91uxJcBZXhjvjQQnEGTVX3zwhdq93XjVQqF++zsKkP2pu25B6te3xL/svZx6oWdh5i1NTZ6+ruXpzcd7iTamRIErJszTQG5me3Ozu3ph+arhh6XpTmr8oF0R11/SWmpZurBQWdfSPXDF/Syr5Y2Z/PR0BHim7nwtnmZXhzmRIcsQZ05dsTNsT3a17/JGh3oOXBk9OmtyU7Td/m3fTQKX5/fvrNj99OLjxD9f2x42Z2+zORw+EaXmlqpNXngKw9vDJiw+ufqA+fuiSaf3HHx8X3HHo8ATU9qz3ZrTeWnJz2vrDLff97rPDrR/snUkB5JOV6MeHPRCQ7VwZ7kyGnERQAC79MBU7e3BaVSHl7VuF9MVPl1uWbkjZF3oq6fW3H7jc1b9R/av18+8sNCwYMH7dv/HcBXJVwYonQH3pqJ+OHllDTX7kwtKMd8c/Xz3rffx+2fJe1mQ2BuWWzLqUtt3tgp+sfKg5caB4bzq1+zEfEJhkVoY7k0FYEGNkfJtE6ch3VYniFC28yPm+jchqlUwQJ+k4qUrigIlvnQmicUUbKIg9OEgMgqLKF1SqI+d8xyQcmeCXkjAJ4/iCssqTykkaicHJa579XCyCnBvOe/owCRFJ57fDXbg3lAExRo4ACNG3TgYARWMBAcTHKMBRJJwhHQgBEEQCoOAIgSAAgQCEsMKTx3qD8qzr1jMW4XOBf8Xx/b4TgKR7dXh7ae/EAogxggMhAxHnEIBEAcR5JAIgQAiEAEEERVAQziAAAQQoZ6ITPVJq1bo4ZQEFvM/bE8SECAJIRf7P0hGJMYJwGkX8HwEgzuMIEJCBQAiCQBAABUdABAEIBEAg8Yk4jJwNfQnAfwAKeufLrUE9EQAAAABJRU5ErkJggg==', 'iVBORw0KGgoAAAANSUhEUgAAAGsAAAAUCAAAAACvoJzEAAAF0ElEQVRIDXXBiVOU5x0H8O/vec/d5VSMicbEBsNEG2NaVjSjJkFRTkFFVzKdzPRv6jHTNJl20qZOptGxEE2K57IE8IAGDQbxRGXX4JYgLLvvvsfz/LobY6Bj+/nQESwiAJIMT4fC/0QAg8CEAgaB8ROhQATAh74QMlhCY5LCCwdMTAAYdIRBYDxBDMGB6ZPAIgaIAQKDGCAwioiJsYQAEwGQJCM5SYZggNjMEQoIYNBfBQg/YhSwalK9JqNAuAYKGEXEYGIisGAGIBQJSYynBJgIgPCo9pWRW5ZiILt699QAMRhF9BfTW1fLEKrncZkLKgvgd6TP2IYToCzIhTXHBDhoyl405zVoKrqmh5gdaldnW3MJuEpn27Mp44XzK2Y1X5YqZVTu+HYy41sg1p2V9bdH2fRQRB+bm6rPzHBo2837qmS+JC/NoOPRoFCeGc5LTVM+aYDcm00slEoSqNzVlwagd9z4Zr9z1tWVJ6SlBOXCgeVqvuGZ0m+VlxyWOgBTenWvdC+QQBF9XNk0eak0HXaEmWc7Z2kU7Ju+KDUDC7aeVcIAA0Fn5ryZMxBoqi3Tx2StifZ+b2RKA0kmdEf3OZK1XNsXnulRZdvQpEaaQ2Bh5yvbhm4oA0X056o9iYeCXdszgp9tz0VOLgT7puNc8XydEz45j4qVv2CQNCXMz8jJ2aHXV/WnYdWHTvj7c6eB9VGpTqhoZU8QiZZ/ybJF9m5b2ZvTLb0NwFHfDUVfPJtlFNGf9HY+rmdtaXDN5vj13au69QNzJ50trw1MNKzq1l7c2nen4q34weSABIhYq9w7cMV6rnH0bvZQ6itt08a+qXfL/1m5O/7QbhV9KaPt+tXYdF8kKG8aH9Xr/gVw9S9PzSoU0UeIvqalzih97oWO5Dmr4p3Rh02Tg+H25AWj8p3xK+8/jGsauDM1GAAgUkbn5JC1ZktvPh9LJfSm+UQo3J5It4xNLN/m3r4T3vVV+sDtYWGu2BmfKkuXAFi940xaEQroI8uVxtq3iY8Fhy6N6WZsdOJQ6oLZ9u2IMLvGk42XbwYK+sHUYIACEnJz9cnMjvApQ8ZS/VW7v76m+4cnrrQ4/W9E0mv7Xtr0udE2fNMtqdiuTgc+EVN52/kkEwroQz9Ceam99O7k1C6Gb/DEhcPJgWWNQvM1de9G4/BwqZY3O1ODAYqIlrecnd5766rUYqlEzXYWUmCit7X8i+ZrD371ae0Lx6qa48lsSLy+McSPjwGwDvfdZxTRh6znLM2XXe7lPQO3A9PQZOeDoZIDlyckZyMl+0auK2br0L24oUlCAXWNJZv/pnSOpRJ2bOwyQxp21c5zW4+aDcnnp79+rnHoLmue6fPhcGKyzKmov3hHEAroj1CmkddLG75LdM7EydNc7f1Hg3LfTL8vAttsyJ0PlIb37g+ZGY0IgLWldD50OtAplkpQbOZLcm0jv6xlqqI32LAmMnJP7E8nEHDEEZGu+APpbqjtyQeEAvpg1Z5PfF1rWnnErak7laL1017HvX5Ruylxi2vUnVfrLo2Ht/VHX/4s8JfPMYO0Ze1y8K4PiiUTeDPa/ahsXeaG2VxxbdwvOTjXY87Wr/08h43zt3hD7elZx9y6+ot/h1BEH4jWKiFoOv69G6muZzw+ive+O1GaeSsqAvcfj403Nhs880lJ03J8moEOIMCvRY8TMMdS/eVzdW8y5Y9Y2bdrjs9Z3LVw3FfrGk6PG1XNpSROpNhfcWB4xA5QRH9QAATA+BExMeMpYhQQQAyAARCIWSgmgAUYRQSAwSgyeVf47xAkUGA7W39+fDYwUES/R4EAg7BI4b8Jxg+IAQKY8f8JZ33DuWTGVgDb7rK2K2MQHqGAfgcQnsVYRHgWYynCEoaoq7k6Nm8ByFfvzHa7puahiH4LEBiEpRhLERiEpRhLERiEp5RvGFAMApAP5YUqy8BAEf0GPyAsYjyLADAIRQwGAWAQnlAgEBgCYBb4CSsCQHjiP9Nz33OAaHKmAAAAAElFTkSuQmCC', 'iVBORw0KGgoAAAANSUhEUgAAAFkAAAATCAAAAADeo/55AAAEwklEQVQ4EVXB6W9UVRwG4Pc9d51O5wIFBREsRUUJLnFviCZqTW2nMKVYQHBP1Ijf/DP8psYFTRGlM+0UwbAkRGNM1E8aQ6JBEQ0RNGKDS6dMZ7nLuednpxNFnofhVzXPhlCZ1FhKQCEEgqYXezQqtWiUAAhq1U4F0AgWCAE6SIS4jKdqtgFAzp3o0AkNYDCPoBACgaUzWgtEQYh5fugzBiAi+JdSTAWXUTROIgKQF87EkQdJSSoIQAACgFZoQ/Af7cepC4AQQRthxKLg/wSWtpEC5IUfS9MCkUKP68QACEAApOlhszMl/pXapb8MgG2rIYI2dQybBZcz1nGrXyCKle8m/AFbzn44vN7Q0c2l9Uj5IgytA43d2kS5qBEkAGxTCnY0KvWJrqdcbcEzWtve/o68iYOmpyIvQVv2rz3r8pjHyncTfiHsaE75O1WsbU+QpiqCl2RM6s5lbJOYbCiALaXcsJi0MSUv2rPKtRqdVR5d8rD4DTqqSlewYG8zvm4TCLDyfckvhNnG+G13lqdtHT/TZV0s1tD5bO4gBjLR9KHEz7yQEJaUcnllIfl1Yse68m+m2fnk0slzrhvv+rheXaR3LRMskObhrocBkJXvS/6ALWcPPr3yh1Vdsz988pw3fmsvvlxz9VRuwEyX8+usoxuXAZaUcltSYzJ/7914269rKaePP7HiQJB35JvrlDp17CUXC+xkMjNMgKyeeuMinVgPbnDSJBPX3+tb+cbj3U7Dk8kVdwfFZX0ACAFRDIYUaNWLS0c1LVRf3XxzuWMosYNZw3BspAcLLD2ZGcE8Xjg9rrYE1Z8+u+8u83PZod3fc2zmiRwU9wVb54o39QIgBEQxGCKpzNtdBf7yUWz0oz3ljryy9flDYicj3USLHZczI5jHmW/LwSA8lqrPvv/H8Or6e/n1547XLP/JxUV/5x/Fe24HQLQUgyGSafzWPb1Hzvfd8mepf91kdih1D/48ckNlz7Y1RIulJ/1HAAijL8eXPCRWtnhh98uF20PzyqZbBfGnP/V3H80O1YsbegEQLcUgr8j6zL7d8YEH79CVicG15Y68il5/dG0tGtvSrdBiJ5OZrQCEv505Eg93Rnpi+cZ3Rq9v1vcU1oeOM3dozQPlzv70QG6IVugDmAuORttNmmLfisHozW3dVuWD+zeM+4N+7a3Ra2X2tcItTjUDwI3Hvcc0U3Dm5L6ugtv87OSmlaVVfd7U2a3OdK+cOfL0oqmg3668u63bPjgKwFjvL9lktHnlyl2ZcGz5dvPBme09X5/cFZj92YHM5OlHbsqmCQDDUm5wUSSGlVN7f9eLG4t2BKqyPzT3fl24arxqR1tudMau2Jw456a8i8ufB2D8vb/njDYjqyxbz4xlwr4vhtc4E+e9wpLXstFDn4+udu0mgHcvwvCardph9WTTRd2z6m6maSnjNaFzqiqKtDW0m7o6yWoAymk6Vpoa0R1+1XhMpeEGs1lKSE/bkV/LhSRAhsqO1OJmyvoJEYMWQkgILhFDEgAhaCNahAIIARDzBIYgAAIQIQhAWDsBMWghAEJwiQCiABCCNqJN0EbMEwhAAAQgAAhAOHcCImghAEJwiQAgAELQRrQJ2oh5AgEIgAAEAAHIP6+yRF0Vk/U/AAAAAElFTkSuQmCC', 'iVBORw0KGgoAAAANSUhEUgAAAFkAAAATCAAAAADeo/55AAAExklEQVQ4EZXB2W+UVRgH4N97zrfN0k5LIagJq6xFkQSBINioIHSB0mLREEVaQ3CN/4kX3BChoRsDpS1UJQTXIERC8IKKIhpUhKA2AtIy7Uxn5jvfeV+LTdOYeOPzUOYSRGEC4X8Twn8TGr4EdvEPJZgihH8Twn8QwhQSTCKmO5c55kfFMJkrjRiTBBMIk2JjLkPYRikbCQACoEaSTAAIDxCEiFnBOGEiEipcOH47C6XWrIFHmELSIS2Y4pojgypi3rmYI4wjANSb3EwACBNCzznztYtw3eOuTzR64ZR6oZjLtzctYoUpiju5BVNIH3y4cex+9mRQPwPjCAClk3UaAGFC6Okzs+fg1ol1ay1R/mJPsE3Yts+uhsIkgRBAQpiUTx3xNytNUbd9xQFAAOhwcqsCQHhAtCXS1sDrzO8V0OC1PrPb8mj/oqrDN5OjsmsO3z1mHHrT7fUahX44LX5JMwATpFPVSpHc6qmpPP5T6Qj2TO+74Qb5XWdvJfLq5dLAxAzAyrP88Y2dKaLihd6S+lzy0rmdM79fYc358y1lxxautwNPuL1evb3eX7c8d64OQOSnU9VKKTOUXrv693kRXfpy55y2WD3Hf16WwbVPm6eZuAEUWW26eDdpuv/DobuuLTpbHwuZNI921E47sKUSQdbr9epjbeWbiBQJEHlHyqqJVNG2L3iaKMmDrTvmdpdutd5YLEr+2dYwG44A0EVc/WrVWgHd/fbD+OaC98unyzcUfzsesLPh0c7wxURgvR5vm9O+ZH1Ol2YJMMHh8moCirHWihdGB0+bQqJxRn9FTaGMf/ykqOmZxS4eMHqsPXjd+JYyA33uhoo8fXD77a6/tiwdPrjtodunRMX26LS/PWxbtdJlSwSYIF1WDXDiz/a1VelbO+YU3tuxrG1mlVN28I9tC7OtdXN9BhVS+bGjag9AQpmBPm+L1t77hZZ9tZWJwc6axX7WOf/NxhWtpU3Dx+c/pR3NDEReurwaYt3rJ16u2Ncw37nTsX3uidKtkj3w/DLOHqqb5zMIevTzy3sfwjjKDPR52yNn6KPpVa0NjwQj7c8vIAdh+smV7eWbSrrcxhCuAmD8dHmNsFWts2rCfU1LstJRN/dIaqM/1NY4vyjvNc3zuRArlnQNtbga4ygz0Oc1EJ+9vCvZXVHP/b9tSt7cYP/oaU6cTD2nr39Qu3L0s1oAxk+X1wjbg6lXOTw67dlU7+91j10894ZCt9fkHru+Y34s8qw+kG+OWwUIaORy/9USCN6F0H6jV59rmNU9LFK7VPfo13LDuT4C3gFggqO/BsK8uyw55mW61MjmL6pXqHQm8xbtdwsbP39pnhcWUve6MwDiUlmlaOwijAaBQHA55zujpdYtOoYj3yhlRSkFgGB8yZYIQwuLm4sLwwPbvKU4ik4MnC2xJp51jQOQsHIjGvmO2AAgAEWVCCHKshtkEBQdZq2UgoAB5kCssBWlycZz5CKEJiEKKYY8XCdihYhEgQCHjaY7V5yIAFEAgvtlUWjgahuLDImGZXE0gQEWt+CRMGkViY10ohAreqEY0gpM8XsSD/2IGAEsNIfsEg1dcU1EAAEg/EMgQgABIIEABAhhAgHCChAAJAABEBAAYgJAAATj/gZShEVeDFObzwAAAABJRU5ErkJggg==', 'iVBORw0KGgoAAAANSUhEUgAAAGIAAAATCAAAAABOsIe2AAAFWElEQVQ4EWXBi49U1R0H8O/vnHvuY+7dGTesoi0FH9QFQ2ujfaWpFNbwmAfdhyyiQBp8FJP2X2kamhoVgc3uDruzM8Aq2NZogzEhJA3EoviIis9KK2wX2Bl27uPce35l3KQ8/HzowhmVQKrZRVqlzAQQbsYgltrVLOxIK9Y9Lfwfs4BlXbQEcmGmABCuIsY1NHNGaaZYMaU5oeYU4duMjCw7sVLb+u+tc+wkDq7RXujN2zF5mZUyAYSb0cw7diLZ0Qm64ppTdgyuQ4xv6FzKmt89lqwaDim2Ba4TO7GXuMZY2okBEG5GM2eUbu1VSS4s33cwWB2k+DY7nAx3qCv7d/miPvuUtglXEaNDUEM8Fql90dMikQAI1zAAAl34tP3BsR+vC3Wy55kjqqiY0jgQcT6Usa/FvN92kPiozv0+fP3r7UZO8VbVFA6B0M4xxU5iVW+tJE7t8m9sSiymKGhLoTLWMilE6KDmW+09P/ylyVMbcsoqKYtI+20lY2nmPWUMEzLdHctLPc/d9oiOGTYyIDPKaB9Wk5TV8NfIXGK1AxlzCriptjPL2CK2IwAEuvTR0bee6XJbTmIKU6qoJs+FhfC3+Sx6DlzYXpjZa4h2BXX56LF/iPbinbXufi2/mDaqsO3Ql1EhfXzJ/kt8xd5+wlS64nOvhunyfonxvP2OvXQwYwAEar3RuL1Isu3aLXnUKlmfLs6np//2VK6x6n7r5D2FkQd+gpNLb5tyBsxksAn+qNnsvPvXzd9V9cEP73bo/aPblzTUr1keDDbqcy+Vl3hjhXI6NbPm/nBv+V4DgEAXT9YK/SIDCKjni1oaL5wb2/idfQN3uWkc/WnbMtVWZvT2sqn5JeTG1KCcWLSWZCb8Wc/Efx7orXZvYNlwK6h5ZV++Pf27W6p2Rai6VwKYCPSfT57vGWAjiIF6vpji85cZ8499b8JsLcSKX+AdXRC83x/Opvwi/FG/FI+s6IMUlHw5jeDyYG+1ewPLRvBwOPbTHxm/+ewj91adirDrbpkJINDc8ck7NqUswUA9X0xf+mrDffN7isvO/UW7wTb77Ksty30yGFfDZjIosT/mlaORFX2QLOsfb77n4thgb7V7PVsN9+Fw9KEfhJ6euLt0wCkLTLkVBkCgf31w4qOnjTQgoJ4vxrs3L9P62crK3CV5/L3SUsdKjn24celhr2ImgyL8UXdITizqg5Tt3Vvu4vCPAyuqt2xgq95VwdTiPk6iFzetrLpladfcCgMg0IWzH08/8JCK7bal6l4x2r1luTX7wuCdLrLswPd/kZDTPLR89WSw0dRFJY+JdNg6YvojRzb3bSsEcyPlZdPuWsedzIbolaQ/F/57cufi8fz6nJhw+xkddP60ffq11WvmxZXxHa/T47PTQVkc/mTIPf+g835jV/bZz/jskSeDWtdQ9HK2Y96fyBfnLx9euzI7sqaR3xKMnO/rfe/4Ez0XD92xrtU8UL7TTAVbUZPDRu71HmV0UPtN2279wY+kGO4dyw1G6W5p/eq1oSWNuchd3ztzdNaKB1fRiz1FZ9wvCl3PV4T5quG2Fj2hnzf88xOlB/XoTLrz7/mioa8bMl4xbOKD3jrbqnllRgfN/VM6bc7YeFmaeH6bQmHFls4lkBbFygRNliqTGackNJDTwoCMxSb1mNqu4MwJ3dCOXE6ElRgvTj2hrVQI7SYCHdQ6ZaTBN1gAIHQwAEYHASAwmHAVgXEjAsBYwCAABAaYACZ0UOuUkRkBYEAAIHQwAIMOAYDAWEBg3IgAMBYYCAAExvWoeSqzGAsIAKGDATA6CACBsYDAuBEBYCxgEAAC43r/A8MHfWPB832lAAAAAElFTkSuQmCC', 'iVBORw0KGgoAAAANSUhEUgAAALQAAAATCAAAAAAcv3i4AAAJzUlEQVRIDbXBeXDU5RkH8O/z/s7dTQClOtPpOFqnHhU00SRsDkCEcJYjhFxkiSB4y51kk3i2ojjaqVPvWsWKOAhoIEEBtaO1XuHwQtt6TJ2ioKIgOTa7+zve930aTTwYZ/pfPx/6mr9BAAg/xvgBAWAAxISfIsYQBkD4/6OjDGYmAAQmfI/xAwLAAEgLgAnfYwJAjCEMgPATWuB/YRAGMQDCENYQhEGkBAMgDKK+7ghJQMMACABpiqWFZzMAwiDCELm3dns+eS6GaKOrprOAc/p0JIDZn5OxlQD5ZoiRGQkSCA0/amZMABq+cJy0heMxmIhBGMBgQMEXOQwhIYkEQEpEMyIwMYQA0Fd9kw5pgHHT5Y7CAJmZUtHC6RwAhEGEIeG+2u15wnMxRJldNZ0FrJXh9G9OEkz7bTXpoLDUjPttHf8y2m2XP6aZMeAsTyvwQ7MZxys4YzNpfIuZgbMzUOxsKfUjvgkNQGamVCQ5kwOAABAA6s6UVSUBaFNlIwDk8O7SyuuzpgBAGEQYErxRuz1PeC6GKLOrprNQh4b2b3+gszgTu2zx+SVV17EXT+8dObo26WbHH3vHsgSYCxpWDtP3rOnIx/EKzthMGt9iMOOCi1cOS21Zfs7TuZ6wAMgRx0orr/MsAkAACAB1HyutbQEMiwHNAIdUUr/MFJoJhEEEEGNA8Ebt9jzhuRgira6ajkJto+fwzEuXGl7Mt/2SmlbLeH/6FdcULrkyJ/hs0qXNRKw5XtnsqgPTFrXiOAwmAIQBxFpz8dyk65ufTJ58t3QZAIeiuH6ZRRoAASwAULovf0EjAU7w2y3bTjMOl5978HNhWy+d/ESjZe+LGUU17++KrGiEIV+rC4CcJ890n1xpRnafHBhvzVYGzG2FSkj55ry76qUWET9VUtMmXT+/4C/5i1elR2bPL7vfDbTWF1ycVOb7M9fMmfahFu7enx97t5rEqB3pKXNXubxppa2mrrOV0qowkWRD6U03bYoXfaIReccpP0CW+Pu8Qwruy6dAAKDe/vEVrQCUJ67+vH1Y85vbjPEVbemRj7S1592y+7n0hC/uqty98PFi8+WKB2fZOxd35G2+fseYVXt2Wm/NWD/Lf2Xh1kJFLA/NGvuAQelYGiU1rYbHY8///YWVt6SFc27Bn4JhSurC6tZYsPbB13+2f2yPuG3ja5k5N1Q6tzdELqxvMh9teyo/WLpRCilVUSLJQvPeij9PeXOclfrDut05+UuauoftHmcGa9a9cyIG0Fd944+GAkLs+PWB6kVFdTvzeoobWimMVzdF/jXt3tLps25GKl55nbxk2J0k3q7qKCqobZafTls7sz6ypTv22vythQoiQMdSzLw3pm2vtKaVVNfMe2dNrGh2wr0zH5nOESnllA9iPpvteTbpSN8Hldt6a3acb1H3yDMXrtTF1Y3RMLQgOFRj6pMMCr4sX9LKZGZ3J548Z/K8Fi3d0De6FrSP0QCo/+ikijYMyDh6Y+voC2/uVWULl+GrcWtrzcyYWyePrVtqHpu66KpPJt1dTmJ/VUds7tpZnh2/tnDG2rkZert2a6FiM3OSZwSPJpH7th2vbVOHxv+y0y2bv8z8z7RTOqKGpUJVVtdEfsvGByrEw9c6Fm05afyvdjha+8WLl/WUrK01s5YioUMVr0+yNns/r2y4zlq/koXbXjhqQTKattbdGJhi+7kmAOpOldQmAQWYCBccfskf3l2yqJG75pqhYE5eVZxY5aTLEsv/Pff2afaIZxNP8QyQqdXymrqbZoc5L81vL9DKRqDZpbBr/uplRT0+G5evTYmSL1ihuRFsGCpUZXVN5GfL8+4sP7qp9MVL1xdvaIEe/1RmUlXrnhn3zRGR3kh/jg5VPJFkO+3unvPArPzezqJXLnnsvNKaJpmTd2TXGW9VPn+2CYC6UyV1zQCzGWDLuiOLV9vd8YtX8Bel66cq0lKPWbDKSZcllh8qv6vaV/vmvBibdMdsw2R9cOIds021p669gGOeEkzZKPzC0RviVdcqYh3pm1B7pROaAhDEUpXWNRFlS4sXJradqffXPjOKhVz0113nxee3fjR9bZXnmF401KEqSTQzG/KpG184VNNZkHlz/s5RpdUrwn2JrXl4vaGjUAOg7lRJXTPAkb7owQlrTq/cVtpXPq/N65tQ1RJawjBGJVbb6bLEcjWmYSUbexObLii6ZIWSRMG4eS2wnluytQCeYzBpp9f4rPzy5aXzmiyQCKh44QrPVgYgAKWL65pIHSi/4qJ57SX+qws7zoO2Dk7+3dRxDS2ZguVXZ2MZONBSliSa2Qo/nra08W91L5wq3p23/ZSZVSv4vYrNcdXV0HGOC4C6UyW1SYAVuw3RhzMNvVuHt+7fEpGP39A5pu/5X5w1bsFKt78sscJY3bknV407vKNgQ1t7Ye8zp5fcsGHfSTz2020F5I849s/Es6eRrNv/mj2xttHOhDbLqbOvl5mYAgSgdHFdE2Xq33slNWvJqrC4+7m9IyrlE63/sPMvbXLvu+H50eE19+aELFVxfZL17urf3IcDkxtXH5n4dee5N3btcj6eunRpeOFnz4yRAKi3u+goBpiXf/jWs6fik2nxh8L4VyNfPeHJ5UDB08HY6jXZTPyyqwzv1keFeedVzxX2PrPKt8/a6erb/ojYPVdvvUBoAHVdPhDvgD+xooUA6NRF9U0YRMx6dOgrWfi0ofbUa3Xzzbtyp6cCo7M4NWFuknnbClITH831tMZ5YRgq+4ki2GpvQnLbrc+focd+OuyVjxKB2/Tg+jwTAPX4oXYBSMcnZUGSHYRRkbYM8k70WFtZFYHUFNFG1iBN2RylAWlaCExF8OwgEloKA3yHiAKSw0Mp8A0pBAYJzSBoTYYyzKxjZCIqY9pZUxi+Q8rsjyLlRI00EbMQ0NpUvuuZkQCuFL4dKMfyjMC0SXuCBQCSh20WAIRvsSFheaFtBdrMRoRvRAMObSuDKMHj0A0MATdtCEihfcuRBuCGTr9yQgCG63PApgyjlmIAbIRBBN9TEoYIhQPKhC45HLCQbqCdINe3smT6jvTc0GZoDUNIGQlyVcY2fVMFht0POxb6TmCyo4wAAB1BYDEAJi+WtRHghLRN0gi1NLSOpaI6NSzSa+b2C+rnnJ6RWWHqTCw0Iz1mtN9ws1A5nqEBSDd7Ur991IYZ2gRAKN/Fj3iWYygnZVI2Ny0MJUSoLX+4op4Y/Jw0a0caygAQWo7ZF9FWz4geMyLTuTLqkR2y1BCaHZ9tAHREgTCAQQCIwYIBAgNgDCIADAJADE0gAIzvMGEA4VuMAQRAaIBwPIY2iPEtBsD4DmEAaQIIYDABIAxgsGB8j/CN/wKxSN6qzP6plQAAAABJRU5ErkJggg==', 'iVBORw0KGgoAAAANSUhEUgAAAC8AAAATCAAAAAAl9AumAAACy0lEQVQoFT3B72tbVRjA8e9zzr0nt2mX1GXCmMxONmQwQVSYSkGdTNq5xlSXrvOlUJwI/i2yNzoUuo6uTbu4Wp0IvnNMQehE3LS6F/4CkRWa2LRJmtzknsfQgJ+PVH4g6qBI1N3JBNv0GCzEYcom7VTbsEcJ6Kog1TsH4rZXEVRsK0hAQASs2J1U13n2KAavgmz8Sj1tvDfGJCpxIKCoGFGfDMZBB2GPT7ACUrm79MfUMaP+q98enmL5H3qmDhlmO+2kk5nJtOiRxOhN8oBU11b/HpzZHa4tVZ56xZTCN7ru6+/efiicyxR8dPXPmRwQuw71D49PBKjUb3+x7+5bQ+nfb6WiSVNyF3YGN5aOTdTL2clE4oXhSUDiYLYaPjbdBGl8u3J0/cjL/tMT32fOmJJ7s2n1cm66sZKdTAZaqw8uAplKYO1sdgKQrR+vHHp89aK79M6XLi9L7lxQb849d1IWswW/m75We5ee2NG9sX80Aqn+ND/y9PLzjQfjN9Jj4SfDp9QspIo+WgzHso3dD0ZfAMVbNWWXB6Ty8/zI6c+r1cLhheFx93Ftd1/7fC7dteXcSx0zV38vQBUBU3Z5QDbX50dOVS4dnDGlgalWKXe2ueyn0117dbsxEDxyVp16Q48puzwgm+vzj4761YNPRjfbk9GyKYaN948WTTiXuqDNUC1eRAFTdnkVZPOvj048oQLhYlRorbgzua1fbp18ZmAxGo/oURU6alJ63b2GN7J1r3T4WcCwYopmLvuq8fHte+eOXPfnEwsoYE1Yd9fCYidB/l2/MjIKJMOz+08nn7lCYlLJ5Y3X7wdj1gAK+HRtqRo7f/zFA1L7xg7FoNhulHR1aNf4ljrXth6MsCcOozhqhMGOpmR7zZqEPqOgoqiKgCbG8D9FAJHaHWu79AmiCigIqBcBoU8RQGRrLTCePgEUUBBQFUDoUwSQ/wDOozlPDMnDbQAAAABJRU5ErkJggg==', 'iVBORw0KGgoAAAANSUhEUgAAAC8AAAATCAAAAAAl9AumAAACzUlEQVQoFY3BW29UVRgG4Pdbh732dGhLNa2MEaNwaaIxHqAQDvFAU0s7g5BYiRpi1BBC/DsSbpDSCTO0G5UKiTe9gGAUgk4hQcUr00AacWZKy+zZh7XW55iQEO94HmrdkAJPjprXlRAAE3qY8AgxAGL8HxO1bnaNldJSmNtiV7FfHbFJMQ6Yg1g5KdDjrEkC5QFPFDdmlssvWuV/vrHlYF69q6XFx0PaVe/2Ox463gwAKHfzaqyzN3aonNZ/vPT7yOENtr3w16uT8mTpHVFYvPbBMNWGx72s3/vkKQAivfraQNqsj74uaPmP84NL08/z/Yth37sbZ00FtF599kDyfV4OHoq5Z8aIQTopxG7w7N9f5NRaikp/bn4r/2b7dTOVR2FZZt3ayN6+73TZOTUrD6OHAdMVi3c+HKR2IyptvvCRrB26NPCeXtBjMuuc2LYriHTZWnHmwXGAmAFBD2bxGVO7EZVGT4w1/3l7fuNYMUoPhOmM/VSImi47tXb6ld0g8gww/XRl5+4utRvRpu0/2Ga5/0JhvHBqJRe68pwNTVWXnZjpHOkDgRnwna8HjhCotRSV9jRP9X+ezxUn1Nlgn5zho84Vz9weUrx1X+BB7I31aS0+SgC1lqLSrnT+hZ3ZfGFC1/QE+a+2Tln7rZmOdW5SCUAzrV1cmX4aALUbUWkHe6myucJ+VdNTQty6/NJoMF+cFLHONAEgheq9L30eAtS6NVcalQkZe65vv6oFFevCxcvHhs8NTuYmuG8IACcLy8dkmAuAVu6c3rINxErUZUXW5ftOwJ1Mxn+TFZkDIAD0sL5KAOTLb9Lqr7KrAJapSYPUpAZgKTPhnPHoIQDegwSBwEzptVgQAS5MCnGYhJYAEaCjVSIZAAEQWegt4MmDVhuJ8egRIA8iZkDLjpFpkAgABICCNQgA/S6j9V9ykwMgPCYY/2E8Qgwwepj+BeFiRDD0Ka4JAAAAAElFTkSuQmCC', 'iVBORw0KGgoAAAANSUhEUgAAAC8AAAATCAAAAAAl9AumAAAC3ElEQVQoFW3B22sUZxgH4N/7ft/M7GSTXZOoJTVdaCMtPUAFoXioVsSWSJoD0TVNabzqCUvpP9KLXggeMFY022RXmwbshYXakkIvErUYMQpCtPRACyVxd7K7s7sz874tXhQEn4cq1yNPCbBt0Tq8lstQiCJOjGu1aRMlJGRs1MiaEAAFC9lWLASoMmInYQagUCXW2EYOFNCE3ZaRpg/Q6nK0nmGBEiUJi8cgJSRQFTZqIyGoGm25sfFigIJfplbGt7KaKyubR1NnghoB4znBqbgZaeb9TI2AmJd/LmPDU4cAenjz4h8dE64Jp9deftOZ9gej1I8/HetCITss7rnfPugWKMnl17Pu2mTfWEjVxdmO2+9tdH6d9zHiTvuH19N/f/30kBSyw0Kt852jAhVxnTrT1XsTaapfm+m7+9weU3rphv+2O+Pn64yTW/rbz2ZHkrZw7q+PBcK22WoD/XB/PEOVu6d7nv/uSNfnH13REVv0h7kWFl/YFxezI0mYvlA5JkB7JR213LUzQ88QBYvF3LbZ3Y3f37qUGrClDfuBmeqHTmPOHsyE9eO79ooBEsb3Cz2frCdtFCyWcvu/rQQHey9kBt0TQbO9+U53BjrVuS92v6x9pmwSBWCq0anXDggFi8XcG5XjW45SwXu3MdU9WCvJhGPoRFD3U72DyiyAAkm6sXz1U6LytVJuB1/ufdGbC/OpAo/Z2hfb+lm/So1JZNSKEFQBxPE/xaNdtLpyru9VkLIz5YyaIg10Ve7M797uFPx+XwCwkGrkQcALt/LdVF6a3bQTgNFLfEjm4jxLa+H2UM83ekQIAJGot3pxYJP3YHbPK5bKt6Y374WSZCY7D3ScTw/Fxq1OVseuO/0G/yFVuFHpTxuF+WdTEVXm0yxKShxZKIFs3IRrYgBEBEAhiW1SyuGqZaLyTSUBhPE/JTyijEeUACgIANPDJSXBkxEeRwCtLSkpnozwOAL+BcRXWVfHRzXvAAAAAElFTkSuQmCC', 'iVBORw0KGgoAAAANSUhEUgAAAC8AAAATCAAAAAAl9AumAAACxElEQVQoFY3BzWtUVxgH4N97zv2cO/E7KXdhE0yrVAq6MSqKVIlMEmNmYqiiVGqLXen/IroRjaLJJJKxvQoWhUILCrYi1TQTQaSFLkRLQifJxM7MHeeec16l103BRZ+HlspM+P+oUmYhACa8xYR3iPFetDQbu4mUCn6igthiU+3QcdBwmN26ZYRAirV2hLL/ofrs+PNCl7L1w8cbRpLJl7aV4PgaS0++bDNm9ekFBynN04+G14Fqv9x51nEsm1RvPd96UIyGvdL76dcj7TTV3m9k6a/ja5GqV8d4uNumF79HK2ePfGj+vu37vasn3GEWrybDQ/HtJO/U6dsPckhVrvbe7esmqpSj8M/1+1qlXdP+QOuGN2KC+amOz7I37bxW9oR1FEAzY+Koa/Nkf5ekSjkKO7//Ql46eadtr3PLHmSndrZnjxPZeZ2I4vJpAILsy+sOzo2OdFq0UI7CHaO5xfnClSCfuREfReN6/LWgkp1X9quxLXsAsPjhyTdB/dJQp0UL5Sjs+VEtDnZE8oB3ZQ7S5DZpz71mFZQYr5/wCeCHP3+5guOxA12SlmaicPfSePYrRG7OK2b3iwk+CQ6KT1dZycZ+v0GAfHxv2TOw7I37aLEchbteRxu2I3JzfjEYgD7/8YDhm+7hhtC+0gJvOctB0rw42K2pOhOFOxU7jMjNeRPBEInZ+5u3+VOZIVFztKcF4CRUX1WR5w59WqNq+btwJ8XS4cjt84pBQWnv7r1TK4orC4ntVzNagFkIZqqf+fwjhxoPxj/pASDskhy0SnLEENSFZv8fss8xSBGAVtvcxRPtgqr3s4kECImrjHITKcEkWxYnwgLjXwTAvM40W1nQ/HTGMGCE25RGNl0wwI5osExsQooAxNKFFoYWZ1ylAZAgNkwEBoSs+ZZCw0OKADhNSAND1d9crQAQQAYpYvwHIcXgN7CjPDNPMY3KAAAAAElFTkSuQmCC', 'iVBORw0KGgoAAAANSUhEUgAAAIoAAAATCAAAAABqhcozAAAHZ0lEQVRIDYXB6W9U1xkH4N97zrnLzL1ewpKohLKYxZiytIICcdI4izAee2ZsY8AJjVooFaGqmnzon9FGUSogbMHGHo+XAROXFkGiVI2KFIXUNSEllERtA22MwIC3Gc/cufeetwgXIX/ieWhkyArl+Cyt8QCzZoMYjPsIj8VgaCZDhoD2pWFoT2kUYWlMI8xk35NCsT9nEjMxaGTIDrS0PSbcxzrUNikEmgkgPBYzQwgmGQLMJHQofZM0SDNAAAgzeWZBgC3fxEwMGrlkhooLltB4QEdvtsUXKcEACI/FzMBbsbWBBMCsSWlVVD1oDQEQAMJM5Nvsk2dITGPCAwwaGbKD4tAn7l4ATEAhknt380ona2piwmMxM7B/80qtGDjie0FY+vPSYj8aGWABgDCT5av3Cnt8kzBNCzzAoDtDdmCkh8WrEVXiadOYCvKHEmtzprA8sMhGQZ4V+EakACVyFjwttVPQUZm1dCAlG2PlfO94vIIIQEdZU6BOX319VrcTh4Q1KY2iylukheKizLs+lPQN2THxMwLIyKmIR4HhU9GdLPFBd4bsIHukevAHG03fCO18qMbf3lmpI3nf1Ib23EBNkFOQYc4xgogPCQRUNMRU+ZgN37bHFYd8ML5YEIAT5Y06mj0yP9Hj1DtjwvBMiSnpTMrSyQgXQVnXCGQxMkmGkbP8iBo1QzcvJIO1BNOdISu8dO5XA/mf2oHExIkCa7v+v1/tYravXfjxqRu6LHz1O3730/pzv7JBwb9+hvXsXeJmB+vXvuuVj+w3OLTiCxUB6Chr1IHqv7e3x4lFur8NQ7E3gr5Z9CUtbyqoU1HzUlDZmC3tE1vmnLDtQb2q0Yt63hFWpcONVaB7g1Z46t6ejwZ/4ZSNj71XW30X72yfe3zbUyVIR5quVSj68kzrgq7bG6pvp5sW4MapbfONk8/lU81Vlz7daY8ffumH6m5HfKEiAB1ljbrg9I78ssepEzcWk3Hx3J7SMzef+X7h0IsbdM/wc9W3uxoWy87oVt2eX/PsxLG6VcXg3Zo16s8Xm5aBRq/o7OFNz94YWPd8kf8y+GtN3oHE0k63ib3fvFGOQOn8wWRlr5nUZjqa9DPzamCIoPuJOp3rX7H+/Dd7VZBtiy9UBOCkUVean9pfXdPj1kV8knryncSqtFsvVLfRLLrcJMsT5QnZWRrjXjepkXFi4Z+G95r5sWP1VaCxy/zPs6/M9U7Mi1EuU7Vek3dwx8JPL+82L3+2M5q/nYEzkazsNRq12VW2eaJrTQ1UOHF6xY882bl0XWpBjeHn2hsWScFA36wXfKM996boduu0+Oacp4NXFnU7MWmkjWbV6SZZtZcnRKo0pvvcZIiMGwuPb1hjYOxofAXozhV8+PmbMhz65HWz2PG9TaHw9m9dWjwQX5GqrBJnr7UsudfRtLzHbNBmumTLeGptDQxdOMCCclRZ37lqowqybfFFkgAcz2YjkacTbKSderw//PLqka7aZd1OTKq02SxTbpJVe3lCdJVu4T43qZFx68Le+S+YwdjRhirQrauifbgEvi92POX1razW5B1ILilm5lbv3z1ntDu+hPNvNy7vNVvYSEeTfmZeDVTWH1jyfKDy2jm4apPyc23xRZIA9Fit2lfaCLvd2K2+F9f5o+lYRZfbQKrbaJYpN8nyRHlCdpbVh71uUiPj1KFj+TNWOHY4uQJ06+LNP74BwEvP3sopN27owqHGCh7+/Wpvkzt1MF5hTP5u28quSKwsbBOtKiMTMudG3jOTEeSn3DM6AePu8WSFxQC6nITAfarTSfhvbV+G0UxNZaebIJVSreiV9bO43W6WbWVJsy9oMsXROZvtftVSZP3bxhWg7OBHV/cxsT5//bWyLz7YZ1L/t/GlRi412lDhjPY8WV/Sd7V24+EnW3KR9rkNuduZ5FLxft2//tCyGP8uVP3tg30leuA/tRVuSIw+7CxIAKrTjRdScxMy8/WOJZ1OQujT4U+KA2GrH22PNMn2kqTK2M3jTkekGf84u3vOVGokuRI0/tf21esBmF+fTCxTf8+UU8NA6zwzvHB5lzDs24dI1368tbLN3kbFVHlSeNf7rfCJffTVKcl6j0tfXMiJ5NmtC32TgX6zQUsGVK9bG+SPUfDSx41L+9zasKStJB7pKIkZQcfcBpG26uWAt4OmzpS9bAZXPjQmt5+JLwdlPysqAqDtwBNWUYdKW/mo1oGpiqFUeRnxbRRDEAUKFBZn5zyTdWiTR6Zva99DMDvrTkV9gEMhCyYAmnJC8gw3r3OGk3UDFpqgARCUKnBgsAhCYU+FUV/aOQUxebClAjQ+xJaHaZpAAIFJE+4LBQEgPMQACABjGuERAkMDWgIgBgSDwYDUIGKA8X9MAIgZBIC4cL5F+p2ltRZofIgtD9MYBIDAmMYgAISHGAABYEwjPCI0gwEWmEYAgwECQAAYMzEIAGHk5HhgVjbYPmhsiC0fAANgEAACYxqDABAeYgAEgDGN8AhpgAEQphHA0AQCQAAYMzEIADELDhHazPgfHPaNbqWZ7X8AAAAASUVORK5CYII=', 'iVBORw0KGgoAAAANSUhEUgAAAGgAAAATCAAAAABZkhd/AAAF6ElEQVQ4EV3Be2yVZx0H8O/ved73Pe85px3gRmJiNHFG4h/j1paWc2jpbOlGXc9Cb+d0tHVsGYpsoxdKL26kWQiNzkQTRUXdMJvLFJzlVIEwjMmiqWUraTXRuD+mmdC5wZoe2nN7b8/zs3oak/r50B1TKSZAE0AoYQAMQOD/MFaRJqxhwQwBBkAoIZQwSggAA6BFKC0AMKQiAMQACwUCQFiPNFZRIAglLBgQzKSJUEIoYZQQoAkArWTCFIBgFsMUYJWmiCscUwEgrEdqNpXeJnwTa7S4npyq4A3LHHZh5MqLpgZIi0AYRsEkl3zplRsFCYDurOxbUICwvjZqeQA4KDzUNqYKYQCE9UQw23Vxq/QsrNHieipdqUmLUPb8kIAZmlcNt4SpG1+yivEPNi6bTedYMAOgTCGeHAaUlo5hEOBvyMQ7ThYsDYCwnghmU+lt0rWwJjBnUukKaKHdb5xN73Yih5/cGWs76Rdqc9fLa7r77GJdZs4KYRVlluKpMSaO5CAlAO1TrOeYkAEAwv8QA5D+bCq9XTghrAnMma6LldpWuQ8feeoZ4Udcy4knR233vcThQw91HynzFxqeGiKsovzKjp4BAFF3/EL6s+Kjh7e+/5GiTVc/+YtB056Nyl3Jv10N9R2HtfKXBDGXXdgS/mUfRd/e7Mr5Vs1sXqyAgDPX+t2DgZZhNxtPjnq2emDP2Z2HBoiK8fgP7AIAWs7tPTACQDvi6L8my0/MTenGxCAir469sWNi5s38g7e/0z596LXd5u+SPzwQuvzlX28///zl6oF3Lps3Wl5p8f7Qm67UhGAhUfd9SfloAbHkKDlGTez03rbnApOrK37khgHQnZW9ix4B4toX3u94ouqxqzsW4z2D0Vys83j43f1n4s2JF2ilpv0573D4DMv5tvSuiq4Twc2HJxKPRS5kotOpdJWC8JF+Gi1notr0YskR1jeaf7Jv36NjUk23n2tmAkC5xcbWYQCiENKvD2+rP5V16nu/GrlVP5EyitWnm2q7npWL+x8/+o/E6QM+/Sk5FW2dSBSt3V+v+tJEa4HmO6aqFBvFzY70zo3yPXNWTWrUX2j89DXUJvvEx3X3T4YNBkCZbCw1AmhFBvye22+xUYh1H6eZA6FA+nziyJ7efnu57uDAe62nmsWGN7t/w48QhNJ9ydT4o37k953pKq0seFoY0v/jwYFnqzIBG1/55l3avSCUHOpjYgGAMtlYagRgli5dePnjJ5+OZuqT/fgw/rPmQCmlY70D9nJdd/9C47c63eBG61tlDS+2GBL6VsOLCVO93TFVqcodJdkzIdyqra/WdIwSQdvL9Z3P2J6pGBAAKJONpUYAWNnIzX3jn2v71bZ8on3MW/li54jSwhDbe/rt7J7uflXTOWjQbPfPd1Yf6leBgF/bPgzr2uNTlcoPSU2W7+KDpsPH4u1DYU3CQ03PkGcorKGlXCw1AsDX4d7Ij53epSvyhbnzUf/18XT10m8/teXBnoFQdk/3gBicvH6fX3d7atcrY5NVy5fuj5187Z3NXPvPdCW8jUt/7b30ea1Sf562Grr6IwVlcNDUMq7zZS5KKLO0/+9MDOvIu/NXPoOb+6tf8qvvbJze9MYxUMVUUNt5qrjU1DnMzqmfhuS3j17a6aX7A2vLFVtPnPXv/d4TkxVSMaFrxiPsSkPG2wYkAFmItz4PQAMgAJRRPhGgheUxBAJhBF5E5A1Bzr0FUlZRhZHd5CltFC1Lk6cRMgPXsNgxWciiYEMZrEHKDxGEB2FpT0gwiUAQAxoAAaClomADkByEmAMSyrUk+4ZjkyMjPvuWWYAKsYQK+4pgL5sITEs5bPmGgO3bORV2wSRtVwfaYAHXElhl+U4IAKOECjktAgYJcqKOST5vylukhAfPUDqSi+jsPbar8lFDLnPk7iecMvYZgYxkjXBe20XiMkcqAgK7eF/eWgwZAAiAyEYEA2CU0F0FpbGGsEowYxVjDQEgFhoggMHEhFVMYPwHE1YR/ksLAASANNb5N5ht0HWkcCBsAAAAAElFTkSuQmCC', 'iVBORw0KGgoAAAANSUhEUgAAAFQAAAATCAAAAAArXXXJAAAEw0lEQVQ4EVXBfUxVZRwH8O/vOefccy6iU1ur/6rlWs2cL4jXyxVEfImmISBe8KKYpok5FS4XLiCibs01sxdrrTZzvtDWJHUVm9ZyK5emprm2WlablVstCRUur/ec5znPL+b9A/18qFdZqm+iz4aWJo04lgJAGOOkDAOjhAr6PiCEr6Uhg66FBxBpAUYG3faF1ioAKBAFPIMBEMa4tmcSAJ/9cRIAgSU7rAUepB3Xlsigfw1NJKTIGnYjVXVm2gFAGMPSYhBg9xuWJIaGYVouAhIPyl2V0IQMGuzOu+MTlx0e5LmrthkwABDGRJY1ahMgk3VHggj2z4GZ1Q0UYDxo+oZXTACMUZTqjcSa6e78u99OLljZYo4IW4xABKA8k3yBgaLSxiyXIDy7/dCXT47vq6t7IlQdd8yBrEB/gA1Jdpq04anwhk22odIBAYBSvZFYHfn/LNqYmLG6bdjP9p20luMHgmxIGGpk9rokfE2m/LP4pbhlaBtD4aqE6dseMcEcMWjC3YBrDS4q35o1HPR9EwCleiOxliF7IH/awbxoQuXftDHx60npguhPZ3Vy68DSPwgTftUmi0tl+9dKLYyhvB5fBK9MPF5PxpYW4erOVuE9fyCvqt0/2l7woQWAUqlwrN6SQ/NC7yxZtGPkl7m+337yajD31vtll2KnntX5pe1pATGU/XtZ6IBjKJ19a2Fs0wTZueuTaX8vWRcfd2jnp7N6t79RHItfX3iwxCcA1N83e22L8M6tfqs4vK426JMe903l51MKo0klQzX1KlIVB4gAo6NBLz3waMpJ5W6sneROr3k5izt3X6Cilc2WL1V+dHHJ2ytMH6Ooe7igoiXdveDpjyYUVG02gse2G8rqmlIYbdJeqKZeRariIALE0MTbgY42Cl6enLuyybxe+maxrS+Uns1+4dUS0lItmHXhg4jHjgZAt/vn9w1rNCR4eHFZfWDqyPGcKyu6phRGm7QXqonLSGUDiACVtsYpGrlWvaV2YUkrf19zNC8gbhTtfaz0vaJsLf05vSreRi5hFPX1LKpoFprZ41Cs/mL09GzrfHnXlMJos06HahJupLIBBDAMYmVKN3f+awuijdZvy18vdgavxU5MWran3PSlH6l54bl9ldqQAKjXzaloBaBcI7y67nLV6Rn6YuzjGTnrE74KV7T1FK2v1RZAsJXUWUM9C1/cGinf9nB/fnVy0Dm0+2r23PWbtbY5FIsfbj0zlR0GaLBvXkUjAJmdCq/Z/ld+stYMdZ+aMyuaVDJS3k5tP560JViY59b88HhKbfjuUvauK2ccsyPZGb6xrGKPOtbeNdOt3be8LO7vPXz5EcEA3R0Kr9+CUe7w4uokfbVWiab9J56KxJqlt7h6i/By/jNuEgu4a84zxDOfZUlnzs3xlx46kjR0YqdH7pEdZC55d15VMo25d76YpgHqEZIhAHLNoFQmE1wZJGvQAVMg5XgWE6AhDM8wPXBQDTgme7ZmCrDyDT+QVpQlXCFAlq9IGwDoNhQIADHu0QQGCARixigmJgCCcQ+BAQYLAAyAkEEAGAABoB7NhPswMggAYwwhgwAGAwSAARAyCAADIADUo5lwH0YGAWCMIWQQwGCAADAAQgYBYAAE4H+yQy6Idx2W5wAAAABJRU5ErkJggg==', 'iVBORw0KGgoAAAANSUhEUgAAAGoAAAATCAAAAABdZ8dCAAAFzElEQVQ4Ea3BfWzUdx0H8Pfn+/397n7XuzIbtmCC/8wsOmcWYKWlvT5cy0PbQctc2ysrvaIyHtfHK32ArgPKJJBsy6KZOjY2WLAjMAPC1gh1ISEk6AQxGhejmG1hmUEp9Ppwd7+H7+/78TL9C/uPia8XTfqSNQMEgPD/w7gf3WEBVwAELQj/JpQAIDQDhP8ZE2M+NKlCcyKYNXTQlunwghnthdNh2/MjnuUDIPi+EARIbdoCAGF+2s93PUIOMWE+NDn4u7MRV+24824BicaFL8duv7+EVN7Gi30DoSyA9JM3gx6A7mGZNQAQ5mfOxJ7eP+2Ur3gtLG0AhPvR3bHBs0tktuLvFx+V6aqWjuLpuqPK/LzS6dhr2ACrwsQQAfAiGRUAQJgHE1zjsY0Hp53yFa+FpQ2AcD9K/6n+xSa+ciiUqAld3/iLR8tXn72wKPz2hT+37PYkALdw86ANIGB4QRsA4b9oQMBKRTd1gwlfYiLcj+6m1mzoyDtyfbEcNl4/eGPBkn2HRmP5VYc644OEHKe6fkgDCA6PnX/c+nj98jeMU7t0waWvZejUiApU/6Qyvgsoae2MfkEUvJRY3yWCRw4r3d8rVeEzf/2lHumWCgCDUhj4488X7CqcGpuIDH9yfDo2Mjf2/h/2nVoV75fIccq/v8UkIDK5KTXB+y6feeiN0Q+WD/76/MKjQ2dKs90/rIwnCaWte+ZK23cGZ+vW9wTG9r33xCf1LS+mi6aO1F+Jj5d4ABiUso8fuGbVvLq44VLB0pbds1Wj32742emCbWvi/RI5dsk/DWjgV1+/V9NW23KqVC9/8gX6tP7wuqLWPQHXtSvjvYKjrd2Zsu07ArPR7Z3esviIb75z8IpRvqWH3dh39kgADLotbtWdfqD2klX36kNrX6pzKwbiXfrGxFdWtPQLBuBUJnoUMSlYY0OPNCRxs3G0wcis6itaP9os0+xXxnsFR1uTbtnTo44Xa+76fPWPai332oZz34jFk4H0ysZkEACDHO9ORVvp8+eNnd9aG7+6aCb6QuNHTauP6rKWfqEB2GWJHoGcgJ7bmPoghBvrDN/UXu+KtrdqOexO1sT3z3DR5sHbNa2D0ilpTn6UOFNsW3+rPtxSmEiyW5bYaQFg0LSd7hSLA3tx7MM1p088mI4NtMytGmq2i5sHhASQLU/0EAEC/rG3U4lB42bdKw1Skvdp7UvrtMrPPLGly+WSbdtn1mzeId3iRO8X1S/HDb7c9OEjRe1J7UXbnwsDYNAdlu/89MG2OP9m8KvLusNubOipvFlhzsTiAyQAZCoS3YIARD6ufyX4zMVvUtnWDuWTr5du6xWBGVXy3b7I3dLv9djRRFI4JU0H7pY/+2yYxw5cfqA0kYQXbesIAWBQypZXm60zS+Vna6Z+vNbQJT9YiYCAWxLvlwLgbEWilwDwXKf1Olr/cc48OTK+fHr84cKT/ePL/PZ3d/9+3O85v2uPc/D6e0KVxnfj5P5zj39Wu+M5Vd6e1F400WUAYNA95fmlkYlIVm+9dqJyJr1y78oIAXhs64CPnNnqW0ICvPMvv726UN+qqXqTT/f61sMT+XMnhkP2uremyqbyjvW29QVTxZMFF5oa+ww6PgKjr1sZxRue91JVm3okAAbdU54fkop8uJbUmoOek+8AIOaQA8AxLU8BJIRPjsXaJDtIrhIsg1kOOyrAhtZKhBzfmgm6+Ur4oTQHTMfUXrZgVkiZCfgmAAbdUx4bJDVzwFMkmSHBAPyQS8iR2gsqgNk3IJQMaIW0GZDaIy9kpIPSIyWFyZmIq/JmQ6xNZCIefCbtm4bK5Elp2Mhh0JTn+XmZYDpf2RForSVrgxggtjISgLCyjgnAV5bIRrJ5DvlB3xWmWjBlhDFtUGBKysyiWYRdkFQalvakrS1w/iy7liYiDQIYNOVpwQwQI4cJOQSA8CUGAwSAARBySBNyCGAwQEwACP/BYOQQAAIDTAAIAONfL62rfRLexhkAAAAASUVORK5CYII=', 'iVBORw0KGgoAAAANSUhEUgAAAGwAAAATCAAAAABQebcFAAAGVUlEQVRIDWXBe0zV5x0H4M/3fX+Xw7Vi3dZ0yZJl/aMlsglyxyMiYEUqInguyqVe6tZaKvcKVKRbtVu6rbVxm72tDU5FgRJcxc1pnK0itcOaLt2WzWR/tF2WTjmeA5xzftf3HYwlC/N5KOZEuUyIwmBp064HRlpEczSXK6biRpMASP1uklAVR0gsEtVZgoV7SStRjQMgLCYB0HRci3HNYuACUKTtcG4nRT2WwwkgwNR4nDQuBRZzLdIZ7hVXPJYiAMJiEgDd4dNM1UMe1WGAA1VxXS2aZClMAFICZDsJHlPg/0XXBjtd3Iu5pqrbAGGOBOG/JAC62/vBb6WpNYRGlrLw9/D6iulz6SkU2XO2b7cuAMRyIgmzsvYVDYtZeVvbVPwPd/EfIrThkX4JEOZIEBYIAkCht7rP5oUS8v5x6WFTWbm9Kf+296Tq/rXCffpZ3QAQLQ60utHK0Meax/A4SXc9rm6byYYSK/a3qK4a06XJVC4YE4KYq0gRLs/4pSCNyBXMhibiqnQdrhAACv+58tDGxPHOJTsfS73QMPCtwqqxD5PlqYG/PdmuOgCia3wtqdG/Vzd0kmZ4YtyiJFsj07FK/O2K5aicmQC5KogbQudMCpjEPY4rBIjDFSLBItXVbAA0ZeU07jVGxpckvGC//fKlVO/enz+3Plb54yd2NRMDEFvtb1GlU7T8rZw7Br/v/QfD2nCXy9b+oiTQ7p7s2vCT8s8lEi4/PLvk/OaU2cxPT+et2NFlZG375GLqU20SNOEjK/PWyHIOgO6Ig7+/KHqzI4On0vZPHbGKO2PDx//YO1z6+NOkAoh5Ay0iZaog9+XJDbPq/oGPU/v7xrLsXYfLfB03qo5unv5TsRX/wdDVZeP+V+undo6Pfrs4+CSKvjhaM9E4lCk+qXynnO8+N5zNAVDY7u/7KC3nnbSqS8n5/q7Zkn3pNaeHv749r7HbYADcnECP4fmw+vVqEZfa+M63c4or+iBptnRrwZajlUyBsOVEw3sP7Ug8JqzJwGh6oa/d8fo6aaasptupfeBwirhUN7acA6DP2S3fr1I2/y6t9IhS9cZ6M+9QaeOya2eW5tf32AxAeM22DvFZ4Cun74ueOCBAF5M2HtxIkuIFpeePrRCUGB3shPSMLFl/MCDtycBoeqGv3V7t62AzZcGmz8qOVMG5WjeWwQDQrBUuDJb3nhPbM9c0XP6a5W0OfuBfdyKWX99jSQDOioijOnv6DORHhh+52Thg175ZAcAq/KfY12osnfJOD2Vf2DOqVL60zmNPBkbTC33tjtfXwWbKfW1fVry40WGX68YyGAAKO27tsgfv3ytPXinu/7UaX3Wgxlneu9XIre+xMMfIDXRzZurGzW3HC+RN/3DqY89vAeCu8gcrv7/Rvt5wrEi9Hhi4v/ywz7EmA6Pphb52e7WvQ4mU+9u+ePRH6yjlQt1YBgNAM6bx7tG0p9byP3Snept0s6jH75kB3KwdTU4CgJn8JzoEJMmPgieKnKu7B7+xfku3gIjl+g8MPjeUdS044NWv+o7nrdy+B8oN3/DK7M1dce9397Bw6aae6TV1Hcy8UXMmkwOgadO6HuQj30m6VfmvI9WqndvrYxaAFdUvcBuAVVC/VwGg39oU3Gdn3j2f8drBs5nujp8WP94qDp05S96m5nDF1FD6D/uvPRBZGT33UEnwGSryNyd/WVbTq+4/NvnVv9TEBtN1ABQx3OlV3xxNjMnGa+fSYRUd2GRoAAoCrdwFYK3c2YY5TLxf78i+F9/NkadadbPkWFZjix7PmXrPqVLp2VcHsmnfgKn/rGUwM6vm+VhJbZPuZjd2MLf3DeZ5pW0wiwBQyKbkEFQIO0WEUqRDHEQSIBFLkQCYoYIBkBIOcddlKiQ4hKuQyxRTi2hg0ByyEwWE8emOy0keWwM3VC5mUy2Te+KJcmLXRCIDQLclCUEAYY4gwSAJIACEeRIAAZAACIAEQAAkAMICCUCb+E2f6ZY82qUSI5CUTMAT59evdLozqxuaGebQbW67IJIMcyRBYh4BIMyTAAiABEAAJAACIAEQFkgAypWA4HbLMzoxBgjMk1p8vI6ZSnuL5ZEAKGQ7HHMICyTmEQDCPAmAAEgABEACIAASAGGBBBBfYttkJDvEuJCQIMyRXEjpsR1H000A/wZ8lOt9a2RXlwAAAABJRU5ErkJggg==']


def _template(encoded):
    return cv2.imdecode(np.frombuffer(base64.b64decode(encoded),np.uint8),0)


BUTTON,HEADER,*LABELS=map(_template,_IMAGES)


def _marker():
    return Path(os.getenv("LOCALAPPDATA") or Path.home())/"VW_FillFast"/"sap_defaults.json"


def _identity():
    return {"computer":platform.node(),"client":"L1P/200",
            "views":[VIEWS[i] for i in sorted(WANTED)],"transactions":["MM01","MM02"]}


def complete():
    try:
        return json.loads(_marker().read_text(encoding="utf-8"))==_identity()
    except (OSError,ValueError):
        return False


def _mark_complete():
    path=_marker()
    path.parent.mkdir(parents=True,exist_ok=True)
    tmp=path.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(_identity(),indent=2),encoding="utf-8")
    os.replace(tmp,path)


@dataclass(frozen=True)
class Inputs:
    create: str
    reference: str
    change: str

    def validate(self):
        if any(not value.strip() or any(c in value for c in "\n\r\t") for value in
               (self.create,self.reference,self.change)):
            raise ValueError("Enter all three material numbers.")
        if self.create.casefold()==self.reference.casefold():
            raise ValueError("MM01 material and Copy From must be different.")


def _locate(frame,sap):
    left,top=max(0,sap.left),max(0,sap.top)
    right,bottom=min(frame.width,sap.left+sap.width),min(frame.height,sap.top+sap.height)
    if right<=left or bottom<=top:
        return None
    gray=np.asarray(frame.crop((left,top,right,bottom)).convert("L"))
    best=None
    for scale in (1,.97,1.25,1.5,1.1,.9,1.75,2):
        probe=cv2.resize(BUTTON,None,fx=scale,fy=scale)
        h,w=probe.shape
        if gray.shape[0]<h or gray.shape[1]<w:
            continue
        score=cv2.matchTemplate(gray,probe,cv2.TM_CCOEFF_NORMED)
        _,peak,_,(x,y)=cv2.minMaxLoc(score)
        if peak<.73 or (best and peak<=best[0]):
            continue
        score[max(y-10,0):y+11,max(x-15,0):x+16]=-1
        if score.max()>=peak-.05:
            raise RuntimeError("Multiple Default Setting buttons detected.")
        best=(peak,x+left-round(302*scale),y+top-round(497*scale),scale)
        if peak>.96:
            break
    return best[1:] if best else None


def _crop(frame,anchor,rect):
    return np.asarray(core.pv_crop(frame,anchor,rect).convert("RGB"))


def _match(crop,sample,scale):
    probe=cv2.resize(sample,None,fx=scale,fy=scale)
    return float(cv2.matchTemplate(cv2.cvtColor(crop,cv2.COLOR_RGB2GRAY),probe,cv2.TM_CCOEFF_NORMED).max())


def _inspect(frame,anchor):
    scale=anchor[2]
    if _match(_crop(frame,anchor,(104,1,127,31)),HEADER,scale)<.63:
        raise RuntimeError("Select View(s) title is not confirmed.")
    if _match(_crop(frame,anchor,(298,493,145,28)),BUTTON,scale)<.70:
        raise RuntimeError("Default Setting button moved.")
    selected=set()
    for i,sample in enumerate(LABELS):
        center=83+26*i
        roi=_crop(frame,anchor,(26,center-13,sample.shape[1]+9,26))
        score=_match(roi,sample,scale)
        siblings=(0,1) if i in (0,1) else (4,5,6,7) if 4<=i<=7 else ()
        if score<.63 or any(_match(roi,LABELS[j],scale)>=score-.015 for j in siblings if j!=i):
            raise RuntimeError(f"Cannot confirm row {i+1} ({VIEWS[i]}) in Select View(s). No default saved.")
        # Exclude text, row selectors and the focus rectangle.
        pixels=_crop(frame,anchor,(253,center-6,115,12)).astype(float)
        r,g,b=np.median(pixels,axis=(0,1))
        if r-b>42 and g-b>22 and r>160:
            selected.add(i)
        elif not (b>=r-12 and r>145 and g>155):
            raise RuntimeError(f"Unknown selection colour for {VIEWS[i]}.")
    return frozenset(selected)


def _guard(sap,anchor):
    core.mm02_guard(sap,"views")
    return _inspect(core.screenshot(),anchor)


def _wait_views(sap):
    deadline=core.CONTROL.now()+core.SETTINGS.screen_timeout
    while core.CONTROL.now()<deadline:
        core.CONTROL.checkpoint()
        time.sleep(.25)
        frame=core.screenshot()
        anchor=_locate(frame,sap)
        if anchor:
            core.mm02_guard(sap,"views")
            return anchor,_inspect(frame,anchor)
    raise TimeoutError("Select View(s) did not open. Check the material, SAP message and view defaults.")


def _select(sap,anchor,selected):
    for i in sorted(selected ^ WANTED):
        if _guard(sap,anchor)!=selected:
            raise RuntimeError("The view selection changed unexpectedly.")
        core.step(("Select " if i in WANTED else "Deselect ")+VIEWS[i])
        x,y,_,_=core.cs01_rect(anchor,(17,83+i*26,1,1))
        # Release Ctrl before the next pause/stop checkpoint.
        core.mm02_guard(sap,"views")
        try:
            core.pyautogui.keyDown("ctrl")
            core.pyautogui.click(x,y)
        finally:
            core.pyautogui.keyUp("ctrl")
        expected=selected ^ {i}
        for _ in range(4):
            time.sleep(.16)
            actual=_guard(sap,anchor)
            if actual==expected:
                break
        if actual!=expected:
            raise RuntimeError(f"SAP did not toggle only {VIEWS[i]}. No default saved.")
        selected=actual
    if _guard(sap,anchor)!=WANTED:
        raise RuntimeError("The eight required views are not selected exactly.")


def _open(sap,code,inputs):
    core.step(f"{code} · Open Select View(s)")
    if code=="MM01":
        rects=core.open_mm01(sap)
        stamp=core.mm01_paste(rects["material"],inputs.create,"Material")
        for key,label,value,tabs in (("industry","Industry","Mechanical engineering",1),
                                     ("material_type","Material Type","Unvalued Material",2)):
            core.select_dropdown(label,rects[key],value,rects["material"],tabs=tabs)
        for key,value in (("industry","Mechanical engineering"),("material_type","Unvalued Material")):
            if not core.dropdown_matches(rects[key],value)[1]:
                raise RuntimeError(f"MM01 could not confirm {value}.")
        core.mm01_paste(rects["copy_from"],inputs.reference,"Copy from Material")
        if not core.verify_unchanged(core.screenshot(),rects["material"],inputs.create,stamp):
            raise RuntimeError("MM01 material changed during setup.")
    else:
        core.mm02_guard(sap,"initial")
        core.hotkey("ctrl","/")
        time.sleep(.15)
        core.paste_sap_value("/nMM02","transaction",command=True)
        _,base=core.mm02_wait(sap,"initial")
        rect=(190,211,409,25)
        _,stamp=core.mm02_value(sap,"initial",base,rect,inputs.change,"Material")
        fresh=core.mm02_recheck(sap,"initial",base)
        if not np.array_equal(stamp,core.field_signature(fresh,core.cs01_rect(base,rect))):
            raise RuntimeError("MM02 material changed during setup.")
    core.check_input_window()
    core.press("enter")
    return _wait_views(sap)


def _close(sap,code,anchor):
    time.sleep(.55)
    core.check_input_window()
    frame=core.screenshot()
    if _locate(frame,sap):
        if _guard(sap,anchor)!=WANTED:
            raise RuntimeError("Selection changed. Review the SAP dialog.")
        core.press("esc")
        time.sleep(.4)
    if code=="MM01":
        core.wait_for_initial_screen(sap)
    else:
        core.mm02_wait(sap,"initial")
    if _locate(core.screenshot(),sap) or core.foreground_title()[0]!=sap._hWnd:
        raise RuntimeError(f"{code} still has an open dialog. Review SAP before retrying.")


def run(settings,inputs):
    inputs.validate()
    core.SETTINGS=settings
    core.CONTROL.checkpoint()
    core.configure_tesseract()
    sap=core.find_sap_window()
    core.SAP_WINDOW=sap
    core.maximize_sap(sap)
    core.bring_to_front(sap)
    if core.foreground_title()[0]!=sap._hWnd:
        raise RuntimeError("Close the open SAP dialog before starting setup.")
    for i,(code,save) in enumerate((("MM01",True),("MM02",True),("MM01",False),("MM02",False)),1):
        core.EVENTS.emit("setup_step",code=code,index=i,save=save)
        anchor,selected=_open(sap,code,inputs)
        if save:
            _select(sap,anchor,selected)
            core.step(f"{code} · Saving the eight default views")
            if _guard(sap,anchor)!=WANTED:
                raise RuntimeError("Default views changed before saving.")
            core.click(*core.cs01_rect(anchor,(371,507,1,1))[:2])
        elif selected!=WANTED:
            raise RuntimeError(f"{code} did not retain the requested default views.")
        _close(sap,code,anchor)
        core.EVENTS.emit("progress",done=i,total=4,success=i,failed=0)
    core.CONTROL.checkpoint()
    _mark_complete()
    core.step("MM01 and MM02 default views verified")
